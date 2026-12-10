from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
import io
import io
import os
import zipfile
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones
from PyPDF2 import PdfReader
from PyPDF2.errors import PdfReadError
from django.core import serializers
from django.core.exceptions import PermissionDenied
from django.core.files import File
from django.core.files.uploadedfile import tempfile
from django.core.paginator import Paginator, PageNotAnInteger, EmptyPage
from django.db.models import Prefetch, Q
from django.forms import ValidationError
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.utils.crypto import hashlib
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt, csrf_protect, ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_POST
from django.views.decorators.cache import never_cache
from django.contrib.auth.decorators import login_required
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.models import User
from django.contrib import messages
from django.http import FileResponse, JsonResponse, HttpResponse
from django.template.loader import render_to_string
from django.core.mail import EmailMultiAlternatives
from django.conf import settings
from django.utils.text import get_valid_filename, slugify
from django.contrib.auth.forms import PasswordChangeForm
from django.contrib.auth import update_session_auth_hash

from .models import (
    UserApplication, Project, UserProfile, Log,
    Consumable, Reagent, Equipment, Sample,
    Shelf, Rack, Box, Rooms, Storages, Sample_Locations,
    MSDSFile, MSDSSection, MSDSValidationResult, ProjectLoginEvent,
    TrashConsumable, TrashReagent, TrashEquipment, TrashSample,
    LowStockEmailDelivery, ProjectInvitation,
    ProcurementRequest, EquipmentBooking, Plate, PlateWell, BulkImportJob,
    StorageTemperatureEvent,
)
from .low_stock import get_low_stock_alerts
from .errors import error_response
from .sample_metadata import normalize_sample_metadata
from .dashboard_geography import build_dashboard_geography
from .sample_inventory import (
    SAMPLE_FIELDS, archive_sample, can_edit_samples, can_read_samples,
    csv_literal, prepare_sample, resolve_sample_box, restore_archived_sample,
    sample_export_rows, sample_queryset, save_sample_location, serialize_sample,
)
from .forms import (
    UserApplicationForm, ProjectManagerSignUpForm,
    EditorMemberSignUpForm, LoginForm, UserProfileForm, EquipmentForm, NewProjectForm,
    NotificationScheduleForm, NotificationTimeZoneForm,
)
from .registration_views import registration_email_gate
from .registration_verification import (
    SESSION_KEY, consume_registration_verification, get_verified_registration,
)
from .account_sessions import active_account_sessions, revoke_account_session, revoke_other_account_sessions
from .notification_preferences import notification_overview, send_notification_preview

from .tasks import scan_file_for_viruses
from .utils.validation import handle_validation_error
from .utils.log_utils import log_performance
import csv
import json
import os
import threading
import bleach
import logging
from openpyxl import Workbook
import uuid

security_logger = logging.getLogger('django.security')

# Helper functions
def get_sidebar_urls(project_name):
    return {
        'dashboard_url': reverse('dashboard_consumables',
                                 kwargs={'project_name': project_name}),
        'inventory_url': reverse('consumables',
                                 kwargs={'project_name': project_name}),
        'logs_url': reverse('log', kwargs={'project_name': project_name}),
        'log_export_url': reverse('log_export', kwargs={'project_name': project_name}),
        'trash_url': reverse('trash_reagents',
                             kwargs={'project_name': project_name}),
        'team_url': reverse('team', kwargs={'project_name': project_name}),
        'borrow_loan_url': reverse('borrow_loan', kwargs={'project_name': project_name}),
        'settings_url': reverse('project_settings',
                                kwargs={'project_name': project_name}),
    }


def clean_text_field(value):
    """Sanitize text input to prevent XSS attacks"""
    if value is None:
        return ""
    # Strip harmful tags/attributes while preserving basic formatting
    allowed_tags = ['b', 'i', 'u', 'em', 'strong', 'br', 'p']
    return bleach.clean(str(value), tags=allowed_tags, strip=True)


def get_user_projects(user):
    """Get all projects associated with a user"""
    try:
        user_profile = UserProfile.objects.get(user=user)
        return user_profile.managed_projects.all()
    except UserProfile.DoesNotExist:
        return Project.objects.none()


def send_email_notification(subject, template, context, recipient_list):
    """Generic email notification sender"""
    try:
        email_context = {**context, 'site_url': settings.SITE_URL}
        if template == 'inventory/non_functional_equipment_email_template.html':
            path = reverse('equipment_', kwargs={'project_name': context['equipment'].project.name})
            text_template = 'inventory/emails/equipment.txt'
        else:
            path = context.get('inventory_url', '')
            text_template = 'inventory/emails/low_stock.txt'
        email_context['action_url'] = f'{settings.SITE_URL}{path}'
        html_message = render_to_string(template, email_context)
        text_message = render_to_string(text_template, email_context)
        msg = EmailMultiAlternatives(
            subject,
            text_message,
            settings.DEFAULT_FROM_EMAIL,
            recipient_list
        )
        msg.attach_alternative(html_message, "text/html")
        msg.send()
    except Exception as e:
        security_logger.error(f"Failed to send email: {str(e)}")


def is_low_stock(item):
    threshold = getattr(item, 'threshold_value', None)
    if threshold is None:
        return False
    if isinstance(item, Sample):
        return item.volume < threshold
    if isinstance(item, (Consumable, Reagent)):
        return item.pack_count < threshold
    return False


def send_low_stock_notification(item, was_low=False):
    """Notify the project team once when an item enters low-stock status."""
    if was_low or not is_low_stock(item):
        return

    if isinstance(item, Sample):
        item_type = 'sample'
        item_name = item.sample_id
        quantity = item.volume
        unit = item.volume_unit
        inventory_url = reverse('samples', kwargs={'project_name': item.project.name})
    elif isinstance(item, Reagent):
        item_type = 'reagent'
        item_name = item.name
        quantity = item.pack_count
        unit = 'packs'
        inventory_url = reverse('reagents', kwargs={'project_name': item.project.name})
    else:
        item_type = 'consumable'
        item_name = item.name
        quantity = item.pack_count
        unit = 'packs'
        inventory_url = reverse('consumables', kwargs={'project_name': item.project.name})

    project = item.project
    recipients = set()
    if project.project_manager and project.project_manager.email:
        recipients.add(project.project_manager.email)
    recipients.update(
        email for email in project.project_editors.values_list('email', flat=True)
        if email
    )
    recipients.update(
        email for email in project.project_members.values_list('email', flat=True)
        if email
    )
    if not recipients:
        security_logger.warning(
            "Low-stock alert not sent because project %s has no email recipients",
            project.pk,
        )
        return

    send_email_notification(
        subject=f"Low stock alert: {item_name}",
        template='inventory/shortage_email_template.html',
        context={
            'item_type': item_type,
            'item_name': item_name,
            'quantity': quantity,
            'unit': unit,
            'threshold_value': item.threshold_value,
            'project': project,
            'inventory_url': inventory_url,
        },
        recipient_list=sorted(recipients),
    )


# Authentication Views
def home(request):
    """Home page view"""
    return render(request, 'inventory/home.html')


@login_required
@require_POST
def complete_product_tour(request):
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    profile.has_seen_product_tour = True
    profile.product_tour_completed_at = timezone.now()
    profile.save(update_fields=['has_seen_product_tour', 'product_tour_completed_at'])
    return JsonResponse({'success': True})


def registration_page(request):
    """Registration information page"""
    return render(request, 'inventory/registration_page.html')


@csrf_protect
@never_cache
def user_application(request):
    """Handle new user applications"""
    gate = registration_email_gate(request, 'application')
    if gate is not None:
        return gate
    verified = get_verified_registration(request, 'application')
    if request.method == 'POST':
        form = UserApplicationForm(request.POST, request.FILES, request=request)
        if form.is_valid():
            try:
                with transaction.atomic():
                    consume_registration_verification(request, 'application')
                    form.save()
            except ValidationError as exc:
                form.add_error(None, exc)
            else:
                request.session.pop(SESSION_KEY, None)
                return render(request, 'inventory/confirmed_registration.html', {
                    'message1': 'Your verified application has been submitted for review.',
                    'message2': 'We’ll email you when your coordinator application is approved.',
                })
    else:
        form = UserApplicationForm(request=request, initial={'email': verified.email})

    form.fields['email'].widget.attrs['readonly'] = True

    return render(request, 'inventory/user_application.html', {'form': form})


@never_cache
def register_project_manager(request):
    """Register a new project manager"""
    gate = registration_email_gate(request, 'manager')
    if gate is not None:
        return gate
    verified = get_verified_registration(request, 'manager')
    email = verified.email
    first_name = request.GET.get('first_name')
    last_name = request.GET.get('last_name')

    initial_data = {
        'email': email,
        'first_name': first_name,
        'last_name': last_name
    }

    if request.method == 'POST':
        form = ProjectManagerSignUpForm(request.POST, request=request, initial=initial_data)
        if form.is_valid():
            try:
                project_name = form.cleaned_data['project_name']
                with transaction.atomic():
                    consume_registration_verification(request, 'manager')
                    user = form.save()
                    user_profile, _ = UserProfile.objects.get_or_create(user=user)
                    project = Project.objects.create(name=project_name, project_manager=user)
                    user_profile.managed_projects.add(project)
                request.session.pop(SESSION_KEY, None)
                login(request, user, backend='inventory_system.backends.EmailBackend')

                return redirect(f'/consumables/{project_name}')
            except ValidationError as e:
                form.add_error(None, e)
            except IntegrityError:
                form.add_error(None, 'Those registration details are already in use. Please check them and try again.')
    else:
        form = ProjectManagerSignUpForm(request=request, initial=initial_data)

    form.fields['email'].widget.attrs['readonly'] = True

    return render(request, 'inventory/register_project_manager.html', {
        'form': form,
        'email': email,
        'first_name': first_name,
        'last_name': last_name
    })


@never_cache
def register_user(request):
    """Register a new editor/member user"""
    gate = registration_email_gate(request, 'researcher')
    if gate is not None:
        return gate
    verified = get_verified_registration(request, 'researcher')
    if request.method == 'POST':
        form = EditorMemberSignUpForm(request.POST, request=request)
        if form.is_valid():
            try:
                with transaction.atomic():
                    consume_registration_verification(request, 'researcher')
                    user = form.save()
                    UserProfile.objects.get_or_create(user=user)
            except ValidationError as exc:
                form.add_error(None, exc)
            else:
                request.session.pop(SESSION_KEY, None)
                login(request, user, backend='inventory_system.backends.EmailBackend')
                return render(request, 'inventory/user_account_created.html')
    else:
        form = EditorMemberSignUpForm(request=request, initial={'email': verified.email})

    form.fields['email'].widget.attrs['readonly'] = True

    return render(request, 'inventory/register_user.html', {'form': form})


def login_view(request):
    """User login view"""
    form = LoginForm(request.POST or None)
    if request.method == 'POST':
        if form.is_valid():
            email = form.cleaned_data['email']
            password = form.cleaned_data['password']
            user = authenticate(request, username=email, password=password)

            if user is not None:
                login(request, user)
                try:
                    user_profile = UserProfile.objects.get(user=user)
                    project = user_profile.managed_projects.first()

                    if project:
                        return redirect(f'/consumables/{project.name}')

                    message1 = "No project associated with your account."
                    message2 = "Contact your project coordinator for assistance."
                    return render(request, 'inventory/404_page.html',
                                {'message1': message1, 'message2': message2})
                except UserProfile.DoesNotExist:
                    messages.error(request, "Account not properly set up.")
            else:
                messages.error(request, 'Invalid credentials.')
    return render(request, 'inventory/login.html', {'form': form})


@login_required
def logoutUser(request):
    """Logout the current user"""
    try:
        logout(request)
        return redirect('login')
    except Exception as e:
        security_logger.error(f"Logout error: {str(e)}")
        return JsonResponse({'error': str(e)}, status=500)


@login_required
def change_password(request):
    """Change password view"""
    if request.method == 'POST':
        form = PasswordChangeForm(request.user, request.POST)
        if form.is_valid():
            user = form.save()
            update_session_auth_hash(request, user)
            logout(request)
            message1 = 'Password changed successfully'
            message2 = 'Please login again with your new password'
            return render(request, 'inventory/success_page.html',
                           {'message1': message1, 'message2': message2})
        else:
            messages.error(request, 'Please correct the errors below.')
    else:
        form = PasswordChangeForm(request.user)

    projects = get_user_projects(request.user)
    project = projects.first() if projects.exists() else None

    return render(request, 'inventory/change_password.html', {
        'form': form,
        **get_sidebar_urls(project.name if project else '')
    })


@login_required
@never_cache
def project_settings(request, project_name):
    """Show project settings and save supported notification preferences."""
    project = get_object_or_404(Project, name=project_name)
    has_access = (
        project.project_manager_id == request.user.id
        or project.project_editors.filter(id=request.user.id).exists()
        or project.project_members.filter(id=request.user.id).exists()
    )
    if not has_access:
        return render(request, 'inventory/403_page.html', status=403)

    can_manage_alert_schedule = (
        project.project_manager_id == request.user.id
        or project.project_editors.filter(id=request.user.id).exists()
    )
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    profile_form = UserProfileForm(user=request.user, instance=profile)
    notification_timezone_form = NotificationTimeZoneForm(initial={'time_zone': profile.time_zone})
    notification_schedule_form = NotificationScheduleForm(initial={
        'morning_time': project.low_stock_morning_time, 'evening_time': project.low_stock_evening_time,
    })
    notifications_url = reverse('project_settings', kwargs={'project_name': project.name}) + '#notifications'

    if request.method == 'POST':
        action = request.POST.get('notification_action')
        if action == 'revoke_session':
            current = revoke_account_session(request, request.POST.get('session_id', ''))
            if current is None:
                return error_response(request, 'This session could not be found.', status=404)
            if current:
                logout(request)
                messages.success(request, 'You signed out of this device.')
                return redirect('login')
            messages.success(request, 'That session has been signed out across all Flux projects.')
            return redirect(reverse('project_settings', kwargs={'project_name': project.name}) + '#password-security')
        elif action == 'revoke_other_sessions':
            count = revoke_other_account_sessions(request)
            messages.success(request, f'Signed out {count} other session(s). This device is still signed in.')
            return redirect(reverse('project_settings', kwargs={'project_name': project.name}) + '#password-security')
        elif action == 'profile':
            profile_form = UserProfileForm(
                request.POST,
                request.FILES,
                user=request.user,
                instance=profile,
            )
            if profile_form.is_valid():
                old_picture_name = profile.profile_picture.name
                old_picture_storage = profile.profile_picture.storage
                with transaction.atomic():
                    profile_form.save()
                if (
                    old_picture_name
                    and old_picture_name != profile.profile_picture.name
                ):
                    old_picture_storage.delete(old_picture_name)
                messages.success(request, 'Your profile was updated.')
                return redirect('project_settings', project_name=project.name)
            messages.error(request, 'Please correct the profile details below.')
        elif action == 'clear_login_history':
            if project.project_manager_id != request.user.id:
                return render(request, 'inventory/403_page.html', status=403)
            ProjectLoginEvent.objects.filter(project=project).delete()
            messages.success(request, 'This project’s login history was cleared.')
        elif action == 'send_notification_preview':
            try:
                send_notification_preview(request.user, project, profile)
            except ValidationError as exc:
                messages.error(request, ' '.join(exc.messages))
            else:
                messages.success(request, 'Preview sent. Check your inbox and spam folder.')
            return redirect(notifications_url)
        elif action == 'timezone':
            notification_timezone_form = NotificationTimeZoneForm(request.POST)
            if notification_timezone_form.is_valid():
                profile.time_zone = notification_timezone_form.cleaned_data['time_zone']
                profile.save(update_fields=['time_zone'])
                messages.success(request, 'Your time zone was updated.')
                return redirect(notifications_url)
            messages.error(request, 'Select a valid time zone.')
        elif action == 'schedule':
            if not can_manage_alert_schedule:
                return render(request, 'inventory/403_page.html', status=403)
            notification_schedule_form = NotificationScheduleForm(request.POST)
            if notification_schedule_form.is_valid():
                project.low_stock_morning_time = notification_schedule_form.cleaned_data['morning_time']
                project.low_stock_evening_time = notification_schedule_form.cleaned_data['evening_time']
                project.save(update_fields=[
                    'low_stock_morning_time',
                    'low_stock_evening_time',
                ])
                messages.success(request, 'Low-stock email times were updated.')
                return redirect(notifications_url)
            messages.error(request, 'Check the briefing times below.')
        else:
            messages.error(request, 'Choose a valid notification setting.')
        if action not in {'timezone', 'schedule'} and (action != 'profile' or profile_form.is_valid()):
            return redirect('project_settings', project_name=project.name)

    if not can_manage_alert_schedule:
        for field in notification_schedule_form.fields.values():
            field.widget.attrs['disabled'] = True
    if notification_timezone_form.errors:
        notification_timezone_form.fields['time_zone'].widget.attrs.update({
            'aria-invalid': 'true', 'aria-describedby': 'notificationTimezoneErrors',
        })
    for name, field in notification_schedule_form.fields.items():
        if notification_schedule_form[name].errors or notification_schedule_form.non_field_errors():
            field.widget.attrs.update({'aria-invalid': 'true', 'aria-describedby': 'notificationScheduleErrors'})
    can_view_login_history = project.project_manager_id == request.user.id
    login_events_page = None
    if can_view_login_history:
        team_accounts = User.objects.filter(
            Q(edited_projects=project) | Q(member_projects=project)
        ).distinct()
        login_events_page = Paginator(
            ProjectLoginEvent.objects.filter(
                project=project,
                user__in=team_accounts,
            ).select_related('user'),
            25,
        ).get_page(request.GET.get('login_page'))

    sessions = active_account_sessions(request)
    try:
        ZoneInfo(profile.time_zone)
        sessions_time_zone = profile.time_zone
    except (ZoneInfoNotFoundError, ValueError):
        sessions_time_zone = 'UTC'

    return render(request, 'inventory/settings.html', {
        'project': project,
        'projects': get_user_projects(request.user),
        'profile': profile,
        'profile_form': profile_form,
        'notification_timezone_form': notification_timezone_form,
        'notification_schedule_form': notification_schedule_form,
        'notification_errors': bool(notification_timezone_form.errors or notification_schedule_form.errors),
        **notification_overview(request.user, project),
        'account_sessions': sessions,
        'other_session_count': sum(not row['is_current'] for row in sessions),
        'sessions_time_zone': sessions_time_zone,
        'is_project_manager': project.project_manager_id == request.user.id,
        'can_view_login_history': can_view_login_history,
        'login_events_page': login_events_page,
        'time_zones': sorted(available_timezones()),
        'can_manage_alert_schedule': can_manage_alert_schedule,
        'email_alerts_configured': bool(
            settings.EMAIL_HOST_USER and settings.EMAIL_HOST_PASSWORD
        ),
        **get_sidebar_urls(project_name),
    })


@login_required
@require_GET
def export_project_backup(request, project_name):
    """Download an in-memory ZIP backup containing data for one project."""
    project = get_object_or_404(Project, name=project_name)
    has_access = (
        project.project_manager_id == request.user.id
        or project.project_editors.filter(id=request.user.id).exists()
        or project.project_members.filter(id=request.user.id).exists()
    )
    if not has_access:
        return render(request, 'inventory/403_page.html', status=403)

    msds_files = MSDSFile.objects.filter(
        reagent__project=project
    ).select_related('reagent')
    validation_results = MSDSValidationResult.objects.filter(
        msds_file__reagent__project=project
    )
    shelf_queryset = Shelf.objects.filter(project=project)
    storage_ids = shelf_queryset.values_list('storage_id', flat=True).distinct()
    storage_queryset = Storages.objects.filter(pk__in=storage_ids)
    room_ids = storage_queryset.values_list('room_id', flat=True).distinct()

    datasets = [
        ('project', Project.objects.filter(pk=project.pk)),
        ('logs', Log.objects.filter(project=project)),
        ('consumables', Consumable.objects.filter(project=project)),
        ('reagents', Reagent.objects.filter(project=project)),
        ('equipment', Equipment.objects.filter(project=project)),
        ('samples', Sample.objects.filter(project=project)),
        (
            'sample_locations',
            Sample_Locations.objects.filter(sample__project=project),
        ),
        ('shelves', shelf_queryset),
        ('racks', Rack.objects.filter(project=project)),
        ('boxes', Box.objects.filter(project=project)),
        ('rooms', Rooms.objects.filter(pk__in=room_ids)),
        ('storages', storage_queryset),
        ('trash_consumables', TrashConsumable.objects.filter(project=project)),
        ('trash_reagents', TrashReagent.objects.filter(project=project)),
        ('trash_equipment', TrashEquipment.objects.filter(project=project)),
        ('trash_samples', TrashSample.objects.filter(project=project)),
        ('low_stock_email_deliveries', LowStockEmailDelivery.objects.filter(
            project=project
        )),
        (
            'msds_files',
            msds_files,
            [
                field.name for field in MSDSFile._meta.fields
                if field.name != 'file'
            ],
        ),
        ('msds_validation_results', validation_results),
        (
            'msds_sections',
            MSDSSection.objects.filter(
                validation_results__in=validation_results
            ).distinct(),
        ),
    ]

    archive_buffer = io.BytesIO()
    attachment_manifest = []
    try:
        with zipfile.ZipFile(
            archive_buffer,
            mode='w',
            compression=zipfile.ZIP_DEFLATED,
        ) as archive:
            exported_datasets = []
            for dataset in datasets:
                name, queryset, *field_options = dataset
                serializer_options = {}
                if field_options:
                    serializer_options['fields'] = field_options[0]
                serialized_data = serializers.serialize(
                    'json',
                    queryset,
                    indent=2,
                    **serializer_options,
                )
                archive.writestr(f'data/{name}.json', serialized_data)
                exported_datasets.append({
                    'name': name,
                    'record_count': queryset.count(),
                })

            for msds_file in msds_files:
                safe_filename = get_valid_filename(
                    msds_file.original_filename or 'msds.pdf'
                )
                attachment_path = (
                    f'files/msds/{msds_file.pk}/'
                    f'{safe_filename}'
                )
                with msds_file.file.open('rb') as source:
                    with archive.open(attachment_path, 'w') as destination:
                        for chunk in iter(lambda: source.read(64 * 1024), b''):
                            destination.write(chunk)
                attachment_manifest.append({
                    'msds_file_id': msds_file.pk,
                    'original_filename': msds_file.original_filename,
                    'archive_path': attachment_path,
                })

            archive.writestr(
                'manifest.json',
                json.dumps({
                    'format_version': 1,
                    'generated_at': timezone.now().isoformat(),
                    'project_name': project.name,
                    'datasets': exported_datasets,
                    'attachments': attachment_manifest,
                }, indent=2, ensure_ascii=False),
            )
            archive.writestr(
                'README.txt',
                (
                    f'Flux project backup for {project.name}\n'
                    'This archive is a downloadable snapshot, not an automatic '
                    'restore package.\n'
                    'Save this file to a local, USB, or external drive. Flux '
                    'does not retain this generated archive.\n'
                    'Project records are in data/*.json. Attached MSDS files '
                    'are in files/msds/.\n'
                ),
            )
    except OSError:
        security_logger.exception(
            'Project backup generation failed for project %s',
            project.pk,
        )
        return HttpResponse(
            'The project backup could not be generated. Please try again or '
            'contact your administrator.',
            status=500,
        )

    archive_buffer.seek(0)
    filename = (
        f'flux-project-backup-{slugify(project.name) or "project"}-'
        f'{timezone.now():%Y%m%dT%H%M%SZ}.zip'
    )
    response = FileResponse(
        archive_buffer,
        as_attachment=True,
        filename=filename,
        content_type='application/zip',
    )
    response['Cache-Control'] = 'private, no-store'
    return response


# Project Team Views
@login_required
def team(request, project_name):
    """Team management view"""
    try:
        user = request.user
        project = get_object_or_404(Project, name=project_name)

        # Verify user has access to this project
        if not (project.project_manager == user or 
                project.project_editors.filter(id=user.id).exists() or 
                project.project_members.filter(id=user.id).exists()):
            return JsonResponse({'error': "Unauthorized access"}, status=403)

        editor_ids = set(project.project_editors.values_list('id', flat=True))
        member_ids = set(project.project_members.values_list('id', flat=True))
        team_members = list(User.objects.filter(
            pk__in=editor_ids | member_ids | {project.project_manager_id}
        ).order_by('first_name', 'last_name', 'username'))
        for person in team_members:
            person.team_access = ('Manager' if person.pk == project.project_manager_id
                                  else 'Full' if person.pk in editor_ids else 'Limited')

        context = {
            'project': project,
            'projects': get_user_projects(user),
            'team_members': team_members,
            'editor_count': sum(person.team_access == 'Full' for person in team_members),
            'limited_count': sum(person.team_access == 'Limited' for person in team_members),
            'pending_invitations': project.invitations.filter(status='pending').select_related('invited_by'),
            **get_sidebar_urls(project_name)
        }
        return render(request, 'inventory/team.html', context)

    except Exception as e:
        security_logger.error(f"Team view error: {str(e)}")
        return JsonResponse({'error': str(e)}, status=400)


@login_required
@ensure_csrf_cookie
def invite_project_user(request, project_name):
    """Send a tracked invitation to a researcher or manager collaborator."""
    if request.method != 'POST':
        response = error_response(request, 'Use POST to send an invitation.', status=405)
        response['Allow'] = 'POST'
        return response
    project = get_object_or_404(Project, name=project_name)
    if project.project_manager_id != request.user.pk:
        return error_response(request, 'Only the project manager can invite people.', status=403)
    email = request.POST.get('email', '').strip().lower()
    role = request.POST.get('role', 'researcher')
    if not email or '@' not in email or role not in {'researcher', 'project_manager'}:
        return error_response(request, 'Enter a valid email and invitation role.', status=400)
    invitee = User.objects.filter(email__iexact=email, is_active=True).first()
    if invitee and (
        project.project_editors.filter(pk=invitee.pk).exists()
        or project.project_members.filter(pk=invitee.pk).exists()
        or invitee.pk == project.project_manager_id
    ):
        return error_response(request, 'This account already belongs to the project.', status=409)
    try:
        invitation = ProjectInvitation.objects.create(
            project=project, invited_by=request.user, invitee=invitee,
            email=email, role=role,
        )
    except IntegrityError:
        return error_response(request, 'A pending invitation already exists for this email.', status=409)
    accept_url = request.build_absolute_uri(reverse('accept_project_invitation', kwargs={'token': invitation.token}))
    email_context = {
        'project': project, 'invitation': invitation, 'accept_url': accept_url,
        'inviter': request.user,
    }
    body = render_to_string('inventory/project_invitation_email.txt', email_context)
    try:
        message = EmailMultiAlternatives(
            f'You are invited to join {project.name} on Flux',
            body, settings.DEFAULT_FROM_EMAIL, [email],
        )
        message.attach_alternative(
            render_to_string('inventory/emails/project_invitation.html', email_context),
            'text/html',
        )
        message.send(fail_silently=True)
    except Exception:
        security_logger.exception('Project invitation email failed')
    Log.objects.create(project=project, user=request.user,
                       action=f'Invited {email} as {invitation.get_role_display()}')
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return JsonResponse({'success': True, 'message': f'Invitation sent to {email}.'})
    messages.success(request, f'Invitation sent to {email}.')
    return redirect('team', project_name=project.name)


@login_required
def accept_project_invitation(request, token):
    invitation = get_object_or_404(ProjectInvitation.objects.select_related('project', 'invited_by'), token=token)
    if invitation.is_expired:
        invitation.status = 'expired'
        invitation.save(update_fields=['status'])
        return render(request, 'inventory/success_page.html', {
            'message1': 'This invitation has expired.',
            'message2': 'Ask the project manager to send a new invitation.',
        }, status=410)
    if request.user.email.casefold() != invitation.email.casefold():
        return render(request, 'inventory/403_page.html', status=403)
    if invitation.status != 'pending':
        return redirect('team', project_name=invitation.project.name)
    with transaction.atomic():
        if invitation.role == 'project_manager':
            invitation.project.project_editors.add(request.user)
        else:
            invitation.project.project_members.add(request.user)
        profile, _ = UserProfile.objects.get_or_create(user=request.user)
        profile.managed_projects.add(invitation.project)
        invitation.invitee = request.user
        invitation.status = 'accepted'
        invitation.accepted_at = timezone.now()
        invitation.save(update_fields=['invitee', 'status', 'accepted_at'])
        Log.objects.create(
            project=invitation.project, user=request.user,
            action=f'Accepted invitation as {invitation.get_role_display()}',
        )
    messages.success(request, f'You joined {invitation.project.name}.')
    return redirect('team', project_name=invitation.project.name)


@login_required
@ensure_csrf_cookie
def add_user_to_project(request, project_name):
    """Add user to project team"""
    if request.method != 'POST':
        return JsonResponse({'error': "Invalid request method"}, status=405)

    is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'

    try:
        project = get_object_or_404(Project, name=project_name)
        if project.project_manager_id != request.user.id:
            return JsonResponse(
                {'success': False, 'message': 'Only the project manager can add team members.'},
                status=403,
            )

        email = request.POST.get('email', '').strip()
        role = request.POST.get('role', '')
        if not email or role not in {'Full', 'Limited'}:
            return JsonResponse(
                {'success': False, 'message': 'Enter an account email and access type.'},
                status=400,
            )

        user = User.objects.filter(email__iexact=email).first()
        if user is None:
            return JsonResponse(
                {'success': False, 'message': 'No account was found with that email address.'},
                status=404,
            )

        if user.pk == project.project_manager_id or not user.is_active:
            return JsonResponse(
                {'success': False, 'message': 'Choose an active account other than the project manager.'},
                status=400,
            )

        # Check if user is already in project
        if (
            project.project_editors.filter(pk=user.pk).exists()
            or project.project_members.filter(pk=user.pk).exists()
        ):
            return JsonResponse(
                {'success': False, 'message': 'This user is already part of the project.'},
                status=409,
            )

        with transaction.atomic():
            if role == 'Full':
                project.project_editors.add(user)
            else:
                project.project_members.add(user)

            user_profile, _ = UserProfile.objects.get_or_create(user=user)
            user_profile.managed_projects.add(project)

            Log.objects.create(
                project=project,
                user=request.user,
                action=f'Added {user.get_full_name()} to project'
            )

        if is_ajax:
            return JsonResponse({'success': True})
        return redirect('team', project_name=project.name)

    except Exception as e:
        security_logger.exception(f"Add user error: {str(e)}")
        return JsonResponse(
            {'success': False, 'message': 'The team member could not be added.'},
            status=500,
        )


@login_required
def remove_user(request, project_name, user_id):
    """Remove user from project"""
    if request.method != 'POST':
        return JsonResponse({'success': False, 'message': 'Use POST to remove a member.'}, status=405)
    try:
        user = get_object_or_404(User, id=user_id)
        project = get_object_or_404(Project, name=project_name)

        if project.project_manager_id != request.user.id:
            return JsonResponse({'success': False, 'message': 'Only the project manager can remove members.'}, status=403)
        if user.pk == project.project_manager_id:
            return JsonResponse({'success': False, 'message': 'The project manager cannot be removed.'}, status=400)
        if not (project.project_editors.filter(pk=user.pk).exists() or project.project_members.filter(pk=user.pk).exists()):
            return JsonResponse({'success': False, 'message': 'This account is not a project member.'}, status=404)

        with transaction.atomic():
            project.project_editors.remove(user)
            project.project_members.remove(user)
            user_profile = UserProfile.objects.filter(user=user).first()
            if user_profile:
                user_profile.managed_projects.remove(project)
            Log.objects.create(project=project, user=request.user,
                               action=f'Removed {user.get_full_name() or user.username} from project')

        return JsonResponse({
            'success': True, 'message': f'{user.get_full_name() or user.username} removed successfully'
        }, status=200)

    except Exception as e:
        security_logger.error(f"Remove user error: {str(e)}")
        return JsonResponse({'error': str(e)}, status=500)


@login_required
def edit_user_access(request, project_name, user_id):
    """Change user's access level"""
    if request.method != 'POST':
        return JsonResponse({'error': "Invalid request method"}, status=405)

    try:
        user = get_object_or_404(User, id=user_id)
        project = get_object_or_404(Project, name=project_name)
        if project.project_manager_id != request.user.id:
            return JsonResponse({'success': False, 'message': 'Only the project manager can change access.'}, status=403)
        if user.pk == project.project_manager_id:
            return JsonResponse({'success': False, 'message': 'The project manager always has full access.'}, status=400)
        if not (project.project_editors.filter(pk=user.pk).exists() or project.project_members.filter(pk=user.pk).exists()):
            return JsonResponse({'success': False, 'message': 'This account is not a project member.'}, status=404)
        role = clean_text_field(request.POST.get('role'))
        if role not in {'Full', 'Limited'}:
            return JsonResponse({'success': False, 'message': 'Choose Full or Limited access.'}, status=400)
        with transaction.atomic():
            if role == 'Full':
                project.project_members.remove(user)
                project.project_editors.add(user)
            else:
                project.project_editors.remove(user)
                project.project_members.add(user)
            Log.objects.create(project=project, user=request.user,
                               action=f'Granted {role.lower()} access to {user.get_full_name() or user.username}')
        return JsonResponse({'success': True, 'message': 'Access updated successfully'})

    except Exception as e:
        security_logger.error(f"Edit access error: {str(e)}")
        return JsonResponse({'error': str(e)}, status=500)


# Project Views
@login_required
def create_project(request):
    """Create a new project"""
    if request.method != 'POST':
        return JsonResponse({"error": "Invalid request method"}, status=405)

    form = NewProjectForm(request.POST)
    if not form.is_valid():
        return JsonResponse({'error': form.errors['project_name'][0]}, status=400)

    try:
        project_name = form.cleaned_data['project_name']
        with transaction.atomic():
            project = Project.objects.create(
                name=project_name,
                project_manager=request.user,
            )
            user_profile, _ = UserProfile.objects.get_or_create(user=request.user)
            user_profile.managed_projects.add(project)
            Log.objects.create(
                project=project,
                user=request.user,
                action=f'Created project {project_name}',
            )

        return JsonResponse({
            "message": "Project created successfully",
            "redirect": reverse('consumables', kwargs={'project_name': project_name})
        })

    except Exception as e:
        security_logger.error(f"Create project error: {str(e)}")
        return JsonResponse({'error': str(e)}, status=500)


# Log Views
@login_required
def log(request, project_name):
    """View activity logs"""
    try:
        project = get_object_or_404(Project, name=project_name)
        logs = Log.objects.filter(project=project).order_by('-timestamp')

        context = {
            'project': project,
            'projects': get_user_projects(request.user),
            'logs': Paginator(logs, 50).get_page(request.GET.get('page')),
            **get_sidebar_urls(project_name)
        }
        return render(request, 'inventory/logs.html', context)

    except Exception as e:
        security_logger.error(f"Log view error: {str(e)}")
        return JsonResponse({'error': str(e)}, status=500)


@login_required
def log_export(request, project_name):
    """Download the complete activity log for a project manager's project."""
    project = get_object_or_404(Project, name=project_name)
    if project.project_manager_id != request.user.pk:
        raise PermissionDenied('Only the project manager can download project logs.')
    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = f'attachment; filename="flux-{slugify(project.name)[:60] or "project"}-activity-log.csv"'
    response.write('\ufeff')
    writer = csv.writer(response)
    writer.writerow(['Project', 'Timestamp', 'Actor', 'Action', 'Details'])
    for entry in Log.objects.filter(project=project).select_related('user').order_by('timestamp').iterator():
        details = json.dumps(entry.details or {}, ensure_ascii=True, sort_keys=True)
        cells = [project.name, entry.timestamp.isoformat(), entry.user.get_username() if entry.user else 'System', entry.action, details]
        writer.writerow([("'" + str(cell)) if str(cell).lstrip().startswith(('=', '+', '-', '@', '\t', '\r')) else cell for cell in cells])
    Log.objects.create(project=project, user=request.user, action='Downloaded project activity log')
    return response


# Base Inventory Views
class InventoryItemViews:
    """Base class for inventory item views"""

    @classmethod
    def list_view(cls, request, project_name, template_name, model, count_attr):
        """Generic list view for inventory items"""
        try:
            project = get_object_or_404(Project, name=project_name)
            items = model.objects.filter(project__name=project_name)
            low_stock_alerts = get_low_stock_alerts(project)

            # Pagination
            page = request.GET.get('page', 1)
            paginator = Paginator(items, 50)
            try:
                items_page = paginator.page(page)
            except PageNotAnInteger:
                items_page = paginator.page(1)
            except EmptyPage:
                items_page = paginator.page(paginator.num_pages)

            if count_attr:
                context = {
                    'project': project,
                    'projects': get_user_projects(request.user),
                    template_name: items,
                    'user': request.user,
                    'total_count': model.objects.get_project_stats(project_name)['total_count'],
                    'expiring_soon_count': model.objects.get_project_stats(project_name)['expiring_soon_count'],
                    'low_stock_count': model.objects.get_project_stats(project_name)['low_stock_count'],
                    'page_obj': items_page,
                    'low_stock_alerts': low_stock_alerts,
                    **get_sidebar_urls(project_name)
                }
            else:
                context = {
                    'project': project,
                    'projects': get_user_projects(request.user),
                    template_name: items,
                    'user': request.user,
                    'page_obj': items_page,
                    'low_stock_alerts': low_stock_alerts,
                    **get_sidebar_urls(project_name)
                }

            return render(request, f'inventory/{template_name}.html', context)

        except Exception as e:
            security_logger.error(f"{template_name} list view error: {str(e)}")
            return JsonResponse({'error': str(e)}, status=500)

    @classmethod
    def dashboard_view(cls, request, project_name, template_name, model):
        """Generic dashboard view"""
        try:
            project = get_object_or_404(Project, name=project_name)
            if not can_read_samples(request.user, project):
                return JsonResponse({'error': 'You do not have access to this project.'}, status=403)
            items = list(model.objects.filter(project=project, is_active=True))
            today = timezone.localdate()

            if model in (Consumable, Reagent):
                low_items = [
                    item for item in items
                    if item.threshold_value is not None
                    and item.pack_count < item.threshold_value
                ]
                stock_labels = [item.name for item in items]
                stock_values = [item.pack_count for item in items]
                stock_thresholds = [
                    item.threshold_value if item.threshold_value is not None else None
                    for item in items
                ]
                status_counts = {
                    'Low stock': len(low_items),
                    'Healthy': sum(
                        item.threshold_value is not None
                        and item.pack_count >= item.threshold_value
                        for item in items
                    ),
                    'No threshold': sum(
                        item.threshold_value is None for item in items
                    ),
                }
                expiry_counts = {
                    'Expired': 0,
                    '0–7 days': 0,
                    '8–30 days': 0,
                    '31–90 days': 0,
                    'Over 90 days': 0,
                    'No expiry date': 0,
                }
                for item in items:
                    if not item.expiry_date:
                        expiry_counts['No expiry date'] += 1
                        continue
                    days_left = (item.expiry_date - today).days
                    if days_left < 0:
                        expiry_counts['Expired'] += 1
                    elif days_left <= 7:
                        expiry_counts['0–7 days'] += 1
                    elif days_left <= 30:
                        expiry_counts['8–30 days'] += 1
                    elif days_left <= 90:
                        expiry_counts['31–90 days'] += 1
                    else:
                        expiry_counts['Over 90 days'] += 1
                vendors = {}
                for item in items:
                    vendor = item.vendor.strip() or 'Not specified'
                    vendors[vendor] = vendors.get(vendor, 0) + 1
                vendor_items = sorted(
                    vendors.items(), key=lambda pair: (-pair[1], pair[0])
                )[:8]
                inventory_title = 'Consumables' if model is Consumable else 'Reagents'
                chart_data = {
                    'category': 'stock',
                    'primary_title': f'{inventory_title} stock by item',
                    'primary_labels': stock_labels,
                    'primary_values': stock_values,
                    'primary_thresholds': stock_thresholds,
                    'distribution_title': 'Stock health',
                    'distribution_labels': list(status_counts),
                    'distribution_values': list(status_counts.values()),
                    'secondary_title': 'Expiry outlook',
                    'secondary_labels': list(expiry_counts),
                    'secondary_values': list(expiry_counts.values()),
                    'kpis': [
                        {'label': 'Active items', 'value': len(items), 'tone': 'neutral'},
                        {'label': 'Low stock', 'value': len(low_items), 'tone': 'danger'},
                        {
                            'label': 'Expiring in 30 days',
                            'value': expiry_counts['0–7 days'] + expiry_counts['8–30 days'],
                            'tone': 'warning',
                        },
                        {'label': 'Vendors', 'value': len(vendors), 'tone': 'neutral'},
                    ],
                    'tertiary_title': 'Items by vendor',
                    'tertiary_labels': [pair[0] for pair in vendor_items],
                    'tertiary_values': [pair[1] for pair in vendor_items],
                }
            elif model is Sample:
                low_items = [
                    item for item in items
                    if item.threshold_value is not None and item.volume < item.threshold_value
                ]
                types = {}
                for item in items:
                    types[item.sample_type] = types.get(item.sample_type, 0) + 1
                type_items = sorted(
                    types.items(), key=lambda pair: (-pair[1], pair[0])
                )[:10]
                status_counts = {
                    'Low volume': len(low_items),
                    'Healthy': sum(
                        item.threshold_value is not None
                        and item.volume >= item.threshold_value
                        for item in items
                    ),
                    'No threshold': sum(
                        item.threshold_value is None for item in items
                    ),
                }
                chart_data = {
                    'category': 'samples',
                    'primary_title': 'Sample volume by sample',
                    'primary_labels': [item.sample_id for item in items],
                    'primary_values': [float(item.volume) for item in items],
                    'primary_thresholds': [
                        float(item.threshold_value) if item.threshold_value is not None else None
                        for item in items
                    ],
                    'distribution_title': 'Volume health',
                    'distribution_labels': list(status_counts),
                    'distribution_values': list(status_counts.values()),
                    'secondary_title': 'Samples by type',
                    'secondary_labels': [pair[0] for pair in type_items],
                    'secondary_values': [pair[1] for pair in type_items],
                    'kpis': [
                        {'label': 'Active samples', 'value': len(items), 'tone': 'neutral'},
                        {'label': 'Low volume', 'value': len(low_items), 'tone': 'danger'},
                        {'label': 'Sample types', 'value': len(types), 'tone': 'neutral'},
                        {
                            'label': 'Total volume',
                            'value': round(sum(float(item.volume) for item in items), 2),
                            'tone': 'neutral',
                        },
                    ],
                    'tertiary_title': 'Samples by country',
                    'tertiary_labels': [],
                    'tertiary_values': [],
                }
                countries = {}
                for item in items:
                    country = (item.country or 'Not specified').strip()
                    countries[country] = countries.get(country, 0) + 1
                country_items = sorted(
                    countries.items(), key=lambda pair: (-pair[1], pair[0])
                )[:8]
                country_count = len(countries)
                chart_data['tertiary_labels'] = [pair[0] for pair in country_items]
                chart_data['tertiary_values'] = [pair[1] for pair in country_items]
                chart_data['kpis'][3] = {
                    'label': 'Countries',
                    'value': country_count,
                    'tone': 'neutral',
                }
            else:
                status_counts = {
                    status: sum(item.status == status for item in items)
                    for status, _ in Equipment.STATUS_CHOICES
                }
                calibration_counts = {
                    'Overdue': 0,
                    'Next 30 days': 0,
                    '31–90 days': 0,
                    'Over 90 days': 0,
                    'Not scheduled': 0,
                }
                for item in items:
                    if not item.next_calibration_date:
                        calibration_counts['Not scheduled'] += 1
                        continue
                    days_left = (item.next_calibration_date - today).days
                    if days_left < 0:
                        calibration_counts['Overdue'] += 1
                    elif days_left <= 30:
                        calibration_counts['Next 30 days'] += 1
                    elif days_left <= 90:
                        calibration_counts['31–90 days'] += 1
                    else:
                        calibration_counts['Over 90 days'] += 1
                sources = {}
                for item in items:
                    source = item.source.strip() or 'Not specified'
                    sources[source] = sources.get(source, 0) + 1
                source_items = sorted(
                    sources.items(), key=lambda pair: (-pair[1], pair[0])
                )[:8]
                chart_data = {
                    'category': 'equipment',
                    'primary_title': 'Equipment by status',
                    'primary_labels': [label for label, _ in Equipment.STATUS_CHOICES],
                    'primary_values': list(status_counts.values()),
                    'primary_thresholds': [],
                    'distribution_title': 'Equipment status mix',
                    'distribution_labels': list(status_counts),
                    'distribution_values': list(status_counts.values()),
                    'secondary_title': 'Calibration schedule',
                    'secondary_labels': list(calibration_counts),
                    'secondary_values': list(calibration_counts.values()),
                    'kpis': [
                        {'label': 'Active equipment', 'value': len(items), 'tone': 'neutral'},
                        {'label': 'Operational', 'value': status_counts['operational'], 'tone': 'success'},
                        {
                            'label': 'Needs attention',
                            'value': status_counts['maintenance'] + status_counts['faulty'],
                            'tone': 'warning',
                        },
                        {'label': 'Calibration overdue', 'value': calibration_counts['Overdue'], 'tone': 'danger'},
                    ],
                    'tertiary_title': 'Equipment by source',
                    'tertiary_labels': [pair[0] for pair in source_items],
                    'tertiary_values': [pair[1] for pair in source_items],
                }

            kind = {Consumable: 'consumables', Reagent: 'reagents', Equipment: 'equipment', Sample: 'samples'}[model]
            geography_data = build_dashboard_geography(items, kind)
            if model is Sample:
                chart_data['tertiary_labels'] = [country['name'] for country in geography_data['countries'][:8]]
                chart_data['tertiary_values'] = [country['count'] for country in geography_data['countries'][:8]]
                chart_data['kpis'][3]['value'] = geography_data['summary']['countries']
            context = {
                'chart_data': chart_data,
                'geography_data': geography_data,
                'project': project,
                'projects': get_user_projects(request.user),
                'items': items,
                'low_stock_alerts': get_low_stock_alerts(project),
                **get_sidebar_urls(project_name)
            }
            return render(request, f'inventory/{template_name}.html', context)

        except Exception as e:
            security_logger.error(f"{template_name} dashboard error: {str(e)}")
            return JsonResponse({'error': str(e)}, status=500)

    @classmethod
    def add_item(cls, request, project_name, model, fields, success_message):
        """Generic add item view"""
        if request.method != 'POST':
            return JsonResponse({'error': 'Invalid request method'}, status=405)

        try:
            project = get_object_or_404(Project, name=project_name)
            data = {}

            for field, field_type in fields.items():
                value = request.POST.get(field, '')
                if field_type == 'int':
                    data[field] = int(value) if value else 0
                elif field_type == 'bool':
                    data[field] = value
                elif field_type == 'date':
                    if value:
                        data[field] = datetime.strptime(value, '%Y-%m-%d').date()
                        if data[field] < date.today():
                            return JsonResponse({'error': 'Date cannot be in past'}, status=400)
                else:
                    data[field] = clean_text_field(value)

            # Create the item
            item = model.objects.create(
                    project=project,
                    items_left_in_pack=data['items_per_pack'],
                    **data
            )
            low_stock_alert = is_low_stock(item)
            send_low_stock_notification(item)

            Log.objects.create(
                project=project,
                user=request.user,
                action=f'Added {data.get("name", "item")} to {model.__name__}'
            )

            return JsonResponse({
                'success': True,
                'refresh': True,
                'id': item.id,
                'name': getattr(item, 'name', ''),
                'sample_id': getattr(item, 'sample_id', ''),
                'low_stock': low_stock_alert,
                'low_stock_alert': low_stock_alert,
                'message': success_message
            })

        except ValidationError as e:
            errors = handle_validation_error(e)
            return JsonResponse({'errors': errors}, status=400)
        except ValueError as e:
            security_logger.error(f"Add item validation error: {str(e)}")
            return JsonResponse({'error': f'Invalid input: {str(e)}'}, status=400)
        except Exception as e:
            security_logger.error(f"Add item error: {str(e)}")
            return JsonResponse({'error': str(e)}, status=500)

    @classmethod
    def edit_item(cls, request, item_id, model, fields):
        """Generic edit item view"""
        if request.method != 'POST':
            return JsonResponse({'error': "Invalid request method"}, status=405)

        try:
            item = get_object_or_404(model, id=item_id)
            was_low = is_low_stock(item)
            old_values = {field: getattr(item, field) for field in fields.keys()}
            new_values = {}
            changed_fields = []

            for field, field_type in fields.items():
                value = request.POST.get(field, getattr(item, field))
                if field_type == 'int':
                    new_values[field] = int(value) if value else 0
                elif field_type == 'bool':
                    new_values[field] = value
                elif field_type == 'date':
                    new_values[field] = datetime.strptime(value, '%Y-%m-%d').date() if value else None
                else:
                    new_values[field] = clean_text_field(value)

                if str(old_values[field]) != str(new_values[field]):
                    changed_fields.append(f"{field} (from '{old_values[field]}' to '{new_values[field]}')")

            # Update the item
            for field, value in new_values.items():
                setattr(item, field, value)
            item.save()
            low_stock_alert = is_low_stock(item) and not was_low
            send_low_stock_notification(item, was_low=was_low)

            # Log changes
            if changed_fields:
                action = f"{getattr(item, 'name', 'Item')} updated: " + ", ".join(changed_fields)
            else:
                action = f"{getattr(item, 'name', 'Item')} details viewed (no changes)"

            Log.objects.create(
                project=item.project,
                user=request.user,
                action=action
            )

            return JsonResponse({
                'success': True,
                'refresh': bool(changed_fields),
                'id': item.id,
                'low_stock': is_low_stock(item),
                'low_stock_alert': low_stock_alert,
                **{field: new_values[field] for field in fields.keys()}
            })

        except Exception as e:
            security_logger.error(f"Edit item error: {str(e)}")
            return JsonResponse({'error': str(e)}, status=500)

    @classmethod
    def delete_item(cls, request, project_name, item_id, model, trash_model):
        """Generic delete item view (move to trash)"""
        try:
            project = get_object_or_404(Project, name=project_name)
            item = get_object_or_404(model, id=item_id, project=project)

            if isinstance(item, (Consumable, Reagent)) and (
                item.stock_offers.exists() or item.received_loans.exists()
            ):
                return JsonResponse({
                    'error': 'This item is linked to Borrow & Loan history and must remain in inventory.',
                }, status=400)

            # Create trash record
            trash_data = {field.name: getattr(item, field.name) 
                         for field in item._meta.fields 
                         if field.name not in ['id', 'project']}
            trash_model.objects.create(project=project, **trash_data)

            # Delete original
            item_name = getattr(item, 'name', str(item))
            item.delete()

            Log.objects.create(
                project=project,
                user=request.user,
                action=f'Moved {item_name} to trash'
            )

            return JsonResponse({
                'success': True,
                'refresh': True,
                'message': f'{item_name} moved to trash'
            }, status=200)

        except Exception as e:
            security_logger.error(f"Delete item error: {str(e)}")
            return JsonResponse({'error': str(e)}, status=500)

    @classmethod
    def restore_item(cls, request, project_name, trash_id, model, trash_model):
        """Generic restore item from trash"""
        if request.method != 'POST':
            return JsonResponse({'error': 'Use POST to restore a record.'}, status=405)
        try:
            project = get_object_or_404(Project, name=project_name)
            if not cls.can_manage_archive(request.user, project):
                return JsonResponse({'error': 'Only the project manager or an editor can restore records.'}, status=403)
            trash_item = get_object_or_404(trash_model, id=trash_id, project=project)

            # Archive metadata such as original_id is not an inventory field.
            model_fields = {field.name for field in model._meta.fields}
            item_data = {
                field.name: getattr(trash_item, field.name)
                for field in trash_item._meta.fields
                if field.name in model_fields and field.name not in {'id', 'project'}
            }
            if model is Sample and not item_data.get('collection_date'):
                return JsonResponse({'error': 'This archived sample is missing its collection date and cannot be restored.'}, status=400)
            with transaction.atomic():
                item = model.objects.create(project=project, **item_data)
                trash_item.delete()
                Log.objects.create(
                    project=project,
                    user=request.user,
                    action=f'Restored {getattr(item, "name", "item")} from trash'
                )

            return JsonResponse({
                'success': True,
                'refresh': True,
                'message': f'{getattr(item, "name", "item")} restored'
            })

        except Exception as e:
            security_logger.error(f"Restore item error: {str(e)}")
            return JsonResponse({'error': str(e)}, status=500)

    @classmethod
    def permanent_delete(cls, request, trash_id, trash_model):
        """Generic permanent delete from trash"""
        if request.method != 'POST':
            return JsonResponse({'error': 'Use POST to delete a record.'}, status=405)
        try:
            trash_item = get_object_or_404(trash_model, id=trash_id)
            if not cls.can_manage_archive(request.user, trash_item.project):
                return JsonResponse({'error': 'Only the project manager or an editor can delete archived records.'}, status=403)
            with transaction.atomic():
                Log.objects.create(
                    project=trash_item.project,
                    user=request.user,
                    action=f'Permanently deleted {getattr(trash_item, "name", "item")} from trash'
                )
                trash_item.delete()

            return JsonResponse({
                'success': True,
                'refresh': True,
                'message': 'Item permanently deleted'
            })

        except Exception as e:
            security_logger.error(f"Permanent delete error: {str(e)}")
            return JsonResponse({'error': str(e)}, status=500)

    @classmethod
    def empty_trash(cls, request, project_name, trash_model):
        """Generic empty trash view"""
        if request.method != 'POST':
            return JsonResponse({'error': 'Use POST to empty trash.'}, status=405)
        try:
            project = get_object_or_404(Project, name=project_name)
            if not cls.can_manage_archive(request.user, project):
                return JsonResponse({'error': 'Only the project manager or an editor can empty trash.'}, status=403)
            with transaction.atomic():
                count, _ = trash_model.objects.filter(project=project).delete()
                Log.objects.create(
                    project=project,
                    user=request.user,
                    action=f'Emptied trash ({count} items)'
                )

            return JsonResponse({
                'success': True,
                'refresh': True,
                'message': f'Deleted {count} items from trash'
            })

        except Exception as e:
            security_logger.error(f"Empty trash error: {str(e)}")
            return JsonResponse({'error': str(e)}, status=500)

    @staticmethod
    def can_manage_archive(user, project):
        return project.project_manager_id == user.pk or project.project_editors.filter(pk=user.pk).exists()

    @classmethod
    def export_csv(cls, request, project_name, model, fields, filename):
        """Generic CSV export"""
        try:
            project = get_object_or_404(Project, name=project_name)
            items = model.objects.filter(project=project, is_active=True)

            response = HttpResponse(content_type='text/csv')
            response['Content-Disposition'] = f'attachment; filename="{filename}.csv"'

            writer = csv.writer(response)
            writer.writerow(fields.keys())

            for item in items:
                writer.writerow([getattr(item, field) for field in fields.keys()])

            Log.objects.create(
                project=project,
                user=request.user,
                action=f'Exported {model.__name__} to CSV'
            )

            return response

        except Exception as e:
            security_logger.error(f"CSV export error: {str(e)}")
            return JsonResponse({'error': str(e)}, status=500)

    @classmethod
    def export_excel(cls, request, project_name, model, fields, filename):
        """Generic Excel export"""
        try:
            project = get_object_or_404(Project, name=project_name)
            items = model.objects.filter(project=project, is_active=True)

            workbook = Workbook()
            sheet = workbook.active
            sheet.append(list(fields.keys()))

            for item in items:
                sheet.append([getattr(item, field) for field in fields.keys()])

            response = HttpResponse(
                content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            )
            response['Content-Disposition'] = f'attachment; filename="{filename}.xlsx"'
            workbook.save(response)

            Log.objects.create(
                project=project,
                user=request.user,
                action=f'Exported {model.__name__} to Excel'
            )

            return response

        except Exception as e:
            security_logger.error(f"Excel export error: {str(e)}")
            return JsonResponse({'error': str(e)}, status=500)

    @classmethod
    def export_txt(cls, request, project_name, model, fields, filename):
        """Generic text export"""
        try:
            project = get_object_or_404(Project, name=project_name)
            items = model.objects.filter(project=project, is_active=True)

            response = HttpResponse(content_type='text/plain')
            response['Content-Disposition'] = f'attachment; filename="{filename}.txt"'

            lines = []
            for item in items:
                item_lines = [f"{label}: {getattr(item, field)}" 
                            for field, label in fields.items()]
                lines.extend(item_lines)
                lines.append("")  # Add empty line between items

            response.write('\n'.join(lines))

            Log.objects.create(
                project=project,
                user=request.user,
                action=f'Exported {model.__name__} to text'
            )

            return response

        except Exception as e:
            security_logger.error(f"Text export error: {str(e)}")
            return JsonResponse({'error': str(e)}, status=500)


# Consumable Views
@login_required
def consumables(request, project_name):
    """List consumables view"""
    return InventoryItemViews.list_view(
        request, project_name, 'consumables', Consumable, count_attr=True
    )


@login_required
def dashboard_consumables(request, project_name):
    """Consumables dashboard view"""
    return InventoryItemViews.dashboard_view(
        request, project_name, 'dashboard_consumables', Consumable
    )


@login_required
@ensure_csrf_cookie
def add_consumable(request, project_name):
    """Add new consumable"""
    fields = {
        'name': 'text',
        'product_code': 'text',
        'items_per_pack': 'int',
        'pack_count': 'int',
        'expiry_date': 'date',
        'storage_location': 'text',
        'cold_storage': 'text',
        'oem_temperature': 'int',
        'temperature_unit': 'text',
        'vendor': 'text',
        'vendor_country': 'text',
        'vendor_city': 'text',
        'threshold_value': 'int',
        'notes': 'text'
    }
    return InventoryItemViews.add_item(
        request, project_name, Consumable, fields, 'Consumable added successfully'
    )


@login_required
@ensure_csrf_cookie
def edit_consumable(request, consumable_id):
    """Edit consumable"""
    fields = {
        'name': 'text',
        'product_code': 'text',
        'items_per_pack': 'int',
        'pack_count': 'int',
        'expiry_date': 'date',
        'storage_location': 'text',
        'cold_storage': 'text',
        'oem_temperature': 'int',
        'vendor': 'text',
        'vendor_country': 'text',
        'vendor_city': 'text',
        'threshold_value': 'int',
        'notes': 'text'
    }
    return InventoryItemViews.edit_item(request, consumable_id, Consumable, fields)


@login_required
def delete_consumable(request, project_name, consumable_id):
    """Move consumable to trash"""
    return InventoryItemViews.delete_item(
        request, project_name, consumable_id, Consumable, TrashConsumable
    )


@login_required
def trash_consumables(request, project_name):
    """View trashed consumables"""
    try:
        project = get_object_or_404(Project, name=project_name)
        trash_items = TrashConsumable.objects.filter(project=project)

        context = {
            'project': project,
            'projects': get_user_projects(request.user),
            'trash_items': trash_items,
            'item_type': 'consumables',
            **get_sidebar_urls(project_name)
        }
        return render(request, 'inventory/trash_consumables.html', context)

    except Exception as e:
        security_logger.error(f"Trash consumables view error: {str(e)}")
        return JsonResponse({'error': str(e)}, status=500)


@login_required
def restore_consumable(request, project_name, trash_id):
    """Restore consumable from trash"""
    return InventoryItemViews.restore_item(
        request, project_name, trash_id, Consumable, TrashConsumable
    )


@login_required
def delete_trash_consumable(request, trash_id):
    """Permanently delete consumable from trash"""
    return InventoryItemViews.permanent_delete(request, trash_id, TrashConsumable)


@login_required
def empty_consumable_trash(request, project_name):
    """Empty consumable trash"""
    return InventoryItemViews.empty_trash(request, project_name, TrashConsumable)


@login_required
@ensure_csrf_cookie
def retrieve_consumable(request, consumable_id):
    """Retrieve/use consumable items"""
    if request.method != 'POST':
        return JsonResponse({'error': "Invalid request method"}, status=405)

    try:
        consumable = get_object_or_404(Consumable, id=consumable_id)
        was_low = is_low_stock(consumable)
        option = clean_text_field(request.POST.get('retrieve_by', ''))
        try:
            amount = int(request.POST.get('amount', 0))
        except (TypeError, ValueError):
            return JsonResponse({'error': 'Enter a valid whole-number amount'}, status=400)

        if amount <= 0:
            return JsonResponse({'error': 'Amount must be positive'}, status=400)

        if option == 'Pack size':
            available_items = (
                (consumable.pack_count - 1) * consumable.items_per_pack
                + consumable.items_left_in_pack
                if consumable.pack_count > 0 else 0
            )
            if amount > available_items:
                return JsonResponse({
                    'error': f'Only {available_items} items are available',
                }, status=400)

            # Handle partial pack retrieval logic
            tmp = consumable.items_left_in_pack - amount

            if tmp == 0:
                consumable.pack_count -= 1
                consumable.items_left_in_pack = (
                    consumable.items_per_pack if consumable.pack_count > 0 else 0
                )
                log_msg = f"1 pack of {consumable.name} consumed"
            elif tmp > 0:
                consumable.items_left_in_pack = tmp
                log_msg = f"{amount} items removed from open pack of {consumable.name}"
            else:
                full_packs_used = abs(tmp) // consumable.items_per_pack
                remainder = abs(tmp) % consumable.items_per_pack

                consumable.pack_count -= (full_packs_used + 1)
                consumable.items_left_in_pack = (
                    consumable.items_per_pack if remainder == 0 
                    else consumable.items_per_pack - remainder
                )
                if consumable.pack_count == 0:
                    consumable.items_left_in_pack = 0
                log_msg = (
                    f"{amount} items removed from {consumable.name} - "
                    f"{full_packs_used + 1} packs consumed"
                )
        else:
            # Handle full pack retrieval
            if amount > consumable.pack_count:
                pack_label = 'pack' if consumable.pack_count == 1 else 'packs'
                return JsonResponse({
                    'error': f'Only {consumable.pack_count} {pack_label} are available',
                }, status=400)
            consumable.pack_count -= amount
            if consumable.pack_count == 0:
                consumable.items_left_in_pack = 0
            log_msg = f"{amount} full pack(s) of {consumable.name} consumed"

        consumable.save()
        low_stock = is_low_stock(consumable)
        low_stock_alert = low_stock and not was_low
        send_low_stock_notification(consumable, was_low=was_low)

        Log.objects.create(
            project=consumable.project,
            user=request.user,
            action=log_msg
        )

        return JsonResponse({
            'success': True,
            'refresh': True,
            'message': log_msg,
            'id': consumable.id,
            'name': consumable.name,
            'product_code': consumable.product_code,
            'pack_count': consumable.pack_count,
            'items_left_in_pack': consumable.items_left_in_pack,
            'items_per_pack': consumable.items_per_pack,
            'date_recorded': consumable.date_recorded,
            'expiry_date': consumable.expiry_date,
            'storage_location': consumable.storage_location,
            'threshold_value': consumable.threshold_value,
            'cold_storage': consumable.cold_storage,
            'vendor': consumable.vendor,
            'vendor_country': consumable.vendor_country,
            'vendor_city': consumable.vendor_city,
            'notes': consumable.notes,
            'is_active': consumable.is_active,
            'oem_temperature': consumable.oem_temperature,
            'low_stock': low_stock,
            'low_stock_alert': low_stock_alert
        })

    except Exception as e:
        security_logger.error(f"Retrieve consumable error: {str(e)}")
        return JsonResponse({'error': str(e)}, status=500)


@login_required
@ensure_csrf_cookie
def restock_consumable(request, consumable_id):
    """Restock consumable items to inventory"""
    if request.method != 'POST':
        return JsonResponse({'error': "Invalid request method"}, status=405)

    try:
        consumable = get_object_or_404(Consumable, id=consumable_id)
        option = clean_text_field(request.POST.get('restock_by', ''))
        amount = int(request.POST.get('amount', 0))

        if amount <= 0:
            return JsonResponse({'error': 'Amount must be positive'}, status=400)

        if option == 'Pack size':
            # Handle partial pack return logic
            tmp = consumable.items_left_in_pack + amount

            if tmp <= consumable.items_per_pack:
                consumable.items_left_in_pack = tmp
                log_msg = f"{amount} items returned to open pack of {consumable.name}"
            else:
                full_packs_added = tmp // consumable.items_per_pack
                remainder = tmp % consumable.items_per_pack

                consumable.pack_count += full_packs_added
                consumable.items_left_in_pack = (
                    consumable.items_per_pack if remainder == 0 
                    else remainder
                )
                log_msg = (
                    f"{full_packs_added} pack(s) and {remainder} items "
                    f"returned to {consumable.name} stock"
                )
        else:
            # Handle full pack return
            consumable.pack_count += amount
            log_msg = f"{amount} full pack(s) of {consumable.name} returned"

        consumable.save()

        Log.objects.create(
            project=consumable.project,
            user=request.user,
            action=log_msg
        )

        return JsonResponse({
            'success': True,
            'refresh': True,
            'message': log_msg,
            'id': consumable.id,
            'name': consumable.name,
            'product_code': consumable.product_code,
            'date_recorded': consumable.date_recorded,
            'expiry_date': consumable.expiry_date,
            'storage_location': consumable.storage_location,
            'threshold_value': consumable.threshold_value,
            'pack_count': consumable.pack_count,
            'items_left_in_pack': consumable.items_left_in_pack,
            'items_per_pack': consumable.items_per_pack,
            'cold_storage': consumable.cold_storage,
            'vendor': consumable.vendor,
            'vendor_country': consumable.vendor_country,
            'vendor_city': consumable.vendor_city,
            'notes': consumable.notes,
            'is_active': consumable.is_active,
            'oem_temperature': consumable.oem_temperature,
            'low_stock': is_low_stock(consumable)
        })

    except Exception as e:
        security_logger.error(f"Return consumable error: {str(e)}")
        return JsonResponse({'error': str(e)}, status=500)


@login_required
def export_consumable_csv(request, project_name):
    """Export consumables to CSV"""
    fields = {
        'name': 'Name',
        'product_code': 'Product Code',
        'items_per_pack': 'Items per Pack',
        'items_left_in_pack': 'Items Left',
        'pack_count': 'Pack Count',
        'expiry_date': 'Expiry Date',
        'storage_location': 'Storage Location',
        'threshold_value': 'Threshold Value',
        'vendor': 'Vendor',
        'vendor_country': 'Vendor Delivery Country',
        'vendor_city': 'Vendor Delivery City',
        'date_recorded': 'Date Recorded',
        'oem_temperature': 'Manufacturer Recommended Temperature',
        'cold_storage': 'Cold Storage',
        'notes': 'Notes',
        'is_active': 'Is Active',
    }
    return InventoryItemViews.export_csv(
        request, project_name, Consumable, fields, 'consumables'
    )


@login_required
def export_consumable_excel(request, project_name):
    """Export consumables to Excel"""
    fields = {
        'name': 'Name',
        'product_code': 'Product Code',
        'items_per_pack': 'Items per Pack',
        'items_left_in_pack': 'Items Left',
        'pack_count': 'Pack Count',
        'expiry_date': 'Expiry Date',
        'storage_location': 'Storage Location',
        'threshold_value': 'Threshold Value',
        'vendor': 'Vendor',
        'vendor_country': 'Vendor Delivery Country',
        'vendor_city': 'Vendor Delivery City',
        'date_recorded': 'Date Recorded',
        'oem_temperature': 'Manufacturer Recommended Temperature',
        'cold_storage': 'Cold Storage',
        'notes': 'Notes',
        'is_active': 'Is Active',
    }
    return InventoryItemViews.export_excel(
        request, project_name, Consumable, fields, 'consumables'
    )


@login_required
def export_consumable_txt(request, project_name):
    """Export consumables to text"""
    fields = {
        'name': 'Name',
        'product_code': 'Product Code',
        'items_per_pack': 'Items per Pack',
        'items_left_in_pack': 'Items Left',
        'pack_count': 'Pack Count',
        'expiry_date': 'Expiry Date',
        'storage_location': 'Storage Location',
        'threshold_value': 'Threshold Value',
        'vendor': 'Vendor',
        'vendor_country': 'Vendor Delivery Country',
        'vendor_city': 'Vendor Delivery City',
        'date_recorded': 'Date Recorded',
        'oem_temperature': 'Manufacturer Recommended Temperature',
        'cold_storage': 'Cold Storage',
        'notes': 'Notes',
        'is_active': 'Is Active',
    }
    return InventoryItemViews.export_txt(
        request, project_name, Consumable, fields, 'consumables'
    )


@login_required
def get_consumable_info(request, id):
    """Get the info of a consumable"""
    try:
        consumable = Consumable.objects.get(id=id)

        # Prepare the data to be sent back as a JSON response
        data = {
            'name': clean_text_field(consumable.name),
            'product_code': clean_text_field(consumable.product_code),
            'items_per_pack': consumable.items_per_pack,
            'items_left_in_pack': consumable.items_left_in_pack,
            'pack_count': consumable.pack_count,
            'expiry_date': consumable.expiry_date.strftime('%Y-%m-%d') if consumable.expiry_date else '',
            'date_recorded': consumable.date_recorded.strftime('%Y-%m-%d') if consumable.date_recorded else '',
            'cold_storage': consumable.cold_storage,
            'storage_location': clean_text_field(consumable.storage_location),
            'threshold_value': consumable.threshold_value,
            'vendor': consumable.vendor,
            'vendor_country': consumable.vendor_country,
            'vendor_city': consumable.vendor_city,
            'notes': consumable.notes,
            'is_active': consumable.is_active,
            'oem_temperature': consumable.oem_temperature
        }

        return JsonResponse(data)

    except Exception as e:
        security_logger.error(f"Get consumable info error: {str(e)}")
        return JsonResponse({'error': str(e)}, status=500)


# Reagent Views
@login_required
def reagents(request, project_name):
    """List reagents view with performance optimizations"""
    try:
        project = get_object_or_404(Project, name=project_name)

        # Optimized query with select_related and prefetch_related
        reagents = Reagent.objects.filter(
            project=project,
            is_active=True
        ).select_related('project').prefetch_related(
            Prefetch('msds_files',
                    queryset=MSDSFile.objects.all().only(
                        'id', 'original_filename', 'upload_date', 'scan_result'
                    ).order_by('-upload_date'),
                    to_attr='latest_msds')
        ).only(
            'id', 'project_id', 'name', 'product_code', 'items_per_pack',
            'items_left_in_pack', 'pack_count', 'expiry_date',
            'date_recorded', 'storage_location', 'cold_storage',
            'oem_temperature', 'temperature_unit', 'vendor',
            'country_of_origin', 'hazard_level', 'threshold_value', 'notes'
        )

        # Pagination
        page = request.GET.get('page', 1)
        paginator = Paginator(reagents, 50)  # 50 items per page
        try:
            reagents_page = paginator.page(page)
        except PageNotAnInteger:
            reagents_page = paginator.page(1)
        except EmptyPage:
            reagents_page = paginator.page(paginator.num_pages)

        context = {
            'project': project,
            'projects': get_user_projects(request.user),
            'reagents': reagents_page,
            'user': request.user,
            'total_count': Reagent.objects.get_project_stats(project_name)['total_count'],
            'expiring_soon_count': Reagent.objects.get_project_stats(project_name)['expiring_soon_count'],
            'low_stock_count': Reagent.objects.get_project_stats(project_name)['low_stock_count'],
            'page_obj': reagents_page,
            'low_stock_alerts': get_low_stock_alerts(project),
            **get_sidebar_urls(project_name)
        }
        return render(request, 'inventory/reagents.html', context)

    except Exception as e:
        security_logger.error(f"Reagents view error: {str(e)}")
        return JsonResponse({'error': str(e)}, status=500)


@login_required
def dashboard_reagents(request, project_name):
    return InventoryItemViews.dashboard_view(
        request, project_name, 'dashboard_reagents', Reagent
    )


@login_required
@ensure_csrf_cookie
def add_reagent(request, project_name):
    if request.method != 'POST':
        return JsonResponse({'error': "Invalid request method"}, status=405)

    try:
        project = Project.objects.get(name=project_name)

        # Handle storage condition
        storage_condition = request.POST.get('storage_condition', '')
        if storage_condition == 'other':
            storage_condition = request.POST.get('storage_condition_other', '')

        temperature_unit = request.POST.get('temperature_unit', 'C')

        expiry_date_str = request.POST.get('expiry_date')
        expiry_date = datetime.strptime(expiry_date_str, '%Y-%m-%d').date() if expiry_date_str else None

        if expiry_date < date.today():
            return JsonResponse({
                'error': 'Expiry date cannot be in the past.'
            }, status=400)

        data = {
            'name': clean_text_field(request.POST.get('name', '')),
            'product_code': clean_text_field(request.POST.get('product_code', '')),
            'items_per_pack': int(request.POST.get('items_per_pack', 0)),
            'pack_count': int(request.POST.get('pack_count', 0)),
            'expiry_date': expiry_date,
            'storage_location': clean_text_field(request.POST.get('storage_location', '')),
            'cold_storage': storage_condition,
            'oem_temperature': int(request.POST.get('oem_temperature', 0)),
            'temperature_unit': temperature_unit,
            'vendor': clean_text_field(request.POST.get('vendor', '')),
            'vendor_country': clean_text_field(request.POST.get('vendor_country', '')),
            'vendor_city': clean_text_field(request.POST.get('vendor_city', '')),
            'country_of_origin': clean_text_field(request.POST.get('country_of_origin', '')),
            'hazard_level': int(request.POST.get('hazard_level', 0)),
            'threshold_value': int(request.POST.get('threshold_value', 0)),
            'notes': clean_text_field(request.POST.get('notes', ''))
        }

        # Create a new Reagent instance associated with the active project
        reagent = Reagent(
                project=project,
                items_left_in_pack=data['items_per_pack'],
                **data
        )

        # Validate then save new Reagent instance
        reagent.full_clean()
        reagent.save()

        # Handle MSDS file if included
        if 'msds_file' in request.FILES:
            handle_msds_upload(request.FILES['msds_file'], reagent, request.user)

        Log.objects.create(
                project=project,
                user=request.user,
                action=f'{data["name"]} added to Reagents'
        )

        return JsonResponse({
                'success': True,
                'refresh': True,
                'id': reagent.id,
                'name': reagent.name,
                'has_msds': reagent.msds_files.exists(),
                'msds': get_latest_msds_data(reagent) if reagent.msds_files.exists() else None,
                'message': f'{data["name"]} added to Reagents'
        })

    except ValidationError as e:
        errors = handle_validation_error(e)
        return JsonResponse({'errors': errors}, status=400)
    except Exception as e:
        return JsonResponse({'error': f'Server error: {str(e)}'}, status=500)


@login_required
@ensure_csrf_cookie
def edit_reagent(request, reagent_id):
    """Edit reagent"""
    fields = {
        'name': 'text',
        'product_code': 'text',
        'items_per_pack': 'int',
        'items_left_in_pack': 'int',
        'pack_count': 'int',
        'expiry_date': 'date',
        'storage_location': 'text',
        'cold_storage': 'text',
        'oem_temperature': 'int',
        'vendor': 'text',
        'vendor_country': 'text',
        'vendor_city': 'text',
        'country_of_origin': 'text',
        'hazard_level': 'int',
        'threshold_value': 'int',
        'notes': 'text'
    }

    return InventoryItemViews.edit_item(request, reagent_id, Reagent, fields)


def get_latest_msds_data(reagent):
    msds = reagent.msds_files.latest('upload_date')
    return {
        'id': msds.id,
        'filename': msds.original_filename,
        'uploaded_by': msds.uploaded_by,
        'upload_date': msds.upload_date.strftime('%Y-%m-%d'),
        'scan_result': msds.scan_result,
        'download_url': reverse('download_msds', args=[msds.id])
    }


@login_required
def delete_reagent(request, project_name, reagent_id):
    """Move reagent to trash"""
    return InventoryItemViews.delete_item(
        request, project_name, reagent_id, Reagent, TrashReagent
    )


@login_required
def trash_reagents(request, project_name):
    """View trashed reagents"""
    try:
        project = get_object_or_404(Project, name=project_name)
        trash_items = TrashReagent.objects.filter(project=project)

        context = {
            'project': project,
            'projects': get_user_projects(request.user),
            'trash_items': trash_items,
            'item_type': 'reagents',
            **get_sidebar_urls(project_name)
        }
        return render(request, 'inventory/trash_reagents.html', context)

    except Exception as e:
        security_logger.error(f"Trash reagents view error: {str(e)}")
        return JsonResponse({'error': str(e)}, status=500)


@login_required
def restore_reagent(request, project_name, trash_id):
    """Restore reagent from trash"""
    return InventoryItemViews.restore_item(
        request, project_name, trash_id, Reagent, TrashReagent
    )


@login_required
def delete_trash_reagent(request, trash_id):
    """Permanently delete reagent from trash"""
    return InventoryItemViews.permanent_delete(request, trash_id, TrashReagent)


@login_required
def empty_reagent_trash(request, project_name):
    """Empty reagent trash"""
    return InventoryItemViews.empty_trash(request, project_name, TrashReagent)


@login_required
@ensure_csrf_cookie
def retrieve_reagent(request, reagent_id):
    """Retrieve/use reagent items"""
    if request.method != 'POST':
        return JsonResponse({'error': "Invalid request method"}, status=405)

    try:
        reagent = get_object_or_404(Reagent, id=reagent_id)
        was_low = is_low_stock(reagent)
        option = clean_text_field(request.POST.get('retrieve_by', ''))
        try:
            amount = int(request.POST.get('amount', 0))
        except (TypeError, ValueError):
            return JsonResponse({'error': 'Enter a valid whole-number amount'}, status=400)

        if amount <= 0:
            return JsonResponse({'error': 'Amount must be positive'}, status=400)

        if option == 'Pack size':
            available_items = (
                (reagent.pack_count - 1) * reagent.items_per_pack
                + reagent.items_left_in_pack
                if reagent.pack_count > 0 else 0
            )
            if amount > available_items:
                return JsonResponse({
                    'error': f'Only {available_items} items are available',
                }, status=400)

            # Handle partial pack retrieval logic
            tmp = reagent.items_left_in_pack - amount

            if tmp == 0:
                reagent.pack_count -= 1
                reagent.items_left_in_pack = (
                    reagent.items_per_pack if reagent.pack_count > 0 else 0
                )
                log_msg = f"1 pack of {reagent.name} consumed"
            elif tmp > 0:
                reagent.items_left_in_pack = tmp
                log_msg = f"{amount} items removed from open pack of {reagent.name}"
            else:
                full_packs_used = abs(tmp) // reagent.items_per_pack
                remainder = abs(tmp) % reagent.items_per_pack

                reagent.pack_count -= (full_packs_used + 1)
                reagent.items_left_in_pack = (
                    reagent.items_per_pack if remainder == 0 
                    else reagent.items_per_pack - remainder
                )
                if reagent.pack_count == 0:
                    reagent.items_left_in_pack = 0
                log_msg = (
                    f"{amount} items removed from {reagent.name} - "
                    f"{full_packs_used + 1} packs consumed"
                )
        else:
            # Handle full pack retrieval
            if amount > reagent.pack_count:
                pack_label = 'pack' if reagent.pack_count == 1 else 'packs'
                return JsonResponse({
                    'error': f'Only {reagent.pack_count} {pack_label} are available',
                }, status=400)
            reagent.pack_count -= amount
            if reagent.pack_count == 0:
                reagent.items_left_in_pack = 0
            log_msg = f"{amount} full pack(s) of {reagent.name} consumed"

        reagent.save()
        low_stock = is_low_stock(reagent)
        low_stock_alert = low_stock and not was_low
        send_low_stock_notification(reagent, was_low=was_low)

        Log.objects.create(
            project=reagent.project,
            user=request.user,
            action=log_msg
        )

        return JsonResponse({
            'success': True,
            'refresh': True,
            'message': log_msg,
            'id': reagent.id,
            'name': reagent.name,
            'product_code': reagent.product_code,
            'items_per_pack': reagent.items_per_pack,
            'items_left_in_pack': reagent.items_left_in_pack,
            'pack_count': reagent.pack_count,
            'date_recorded': reagent.date_recorded,
            'expiry_date': reagent.expiry_date,
            'storage_location': reagent.storage_location,
            'threshold_value': reagent.threshold_value,
            'oem_temperature': reagent.oem_temperature,
            'temperature_unit': reagent.temperature_unit,
            'vendor': reagent.vendor,
            'vendor_country': reagent.vendor_country,
            'vendor_city': reagent.vendor_city,
            'country_of_origin': reagent.country_of_origin,
            'hazard_level': reagent.hazard_level,
            'low_stock': low_stock,
            'low_stock_alert': low_stock_alert
        })

    except Exception as e:
        security_logger.error(f"Retrieve reagent error: {str(e)}")
        return JsonResponse({'error': str(e)}, status=500)


@login_required
@ensure_csrf_cookie
def restock_reagent(request, reagent_id):
    """Return reagent items to inventory"""
    if request.method != 'POST':
        return JsonResponse({'error': "Invalid request method"}, status=405)

    try:
        reagent = get_object_or_404(Reagent, id=reagent_id)
        option = clean_text_field(request.POST.get('return_by', ''))
        amount = int(request.POST.get('amount', 0))

        if amount <= 0:
            return JsonResponse({'error': 'Amount must be positive'}, status=400)

        if option == 'Pack size':
            # Handle partial pack return logic
            tmp = reagent.items_left_in_pack + amount

            if tmp <= reagent.items_per_pack:
                reagent.items_left_in_pack = tmp
                log_msg = f"{amount} items returned to open pack of {reagent.name}"
            else:
                full_packs_added = tmp // reagent.items_per_pack
                remainder = tmp % reagent.items_per_pack

                reagent.pack_count += full_packs_added
                reagent.items_left_in_pack = (
                    reagent.items_per_pack if remainder == 0
                    else remainder
                )
                log_msg = (
                    f"{full_packs_added} pack(s) and {remainder} items "
                    f"returned to {reagent.name} stock"
                )
        else:
            # Handle full pack return
            reagent.pack_count += amount
            log_msg = f"{amount} full pack(s) of {reagent.name} returned"

        reagent.save()

        Log.objects.create(
            project=reagent.project,
            user=request.user,
            action=log_msg
        )

        return JsonResponse({
            'success': True,
            'refresh': True,
            'message': log_msg,
            'id': reagent.id,
            'name': reagent.name,
            'product_code': reagent.product_code,
            'items_per_pack': reagent.items_per_pack,
            'items_left_in_pack': reagent.items_left_in_pack,
            'pack_count': reagent.pack_count,
            'date_recorded': reagent.date_recorded,
            'expiry_date': reagent.expiry_date,
            'storage_location': reagent.storage_location,
            'threshold_value': reagent.threshold_value,
            'oem_temperature': reagent.oem_temperature,
            'temperature_unit': reagent.temperature_unit,
            'vendor': reagent.vendor,
            'vendor_country': reagent.vendor_country,
            'vendor_city': reagent.vendor_city,
            'country_of_origin': reagent.country_of_origin,
            'hazard_level': reagent.hazard_level,
            'low_stock': is_low_stock(reagent)
        })

    except Exception as e:
        security_logger.error(f"Return reagent error: {str(e)}")
        return JsonResponse({'error': str(e)}, status=500)


@login_required
def export_reagent_csv(request, project_name):
    """Export reagents to CSV"""
    fields = {
        'name': 'Name',
        'product_code': 'Product Code',
        'items_per_pack': 'Items per Pack',
        'items_left_in_pack': 'Items Left',
        'pack_count': 'Pack Count',
        'expiry_date': 'Expiry Date',
        'storage_location': 'Storage Location',
        'threshold_value': 'Threshold Value',
        'vendor': 'Vendor',
        'vendor_country': 'Vendor Delivery Country',
        'vendor_city': 'Vendor Delivery City',
        'date_recorded': 'Date Recorded',
        'oem_temperature': 'Manufacturer Recommended Temperature',
        'temperature_unit': 'Temperature Unit',
        'country_of_origin': 'Country of Origin',
        'hazard_level': 'Hazard Level'
    }
    return InventoryItemViews.export_csv(
        request, project_name, Reagent, fields, 'reagents'
    )


@login_required
def export_reagent_excel(request, project_name):
    """Export reagents to Excel"""
    fields = {
        'name': 'Name',
        'product_code': 'Product Code',
        'items_per_pack': 'Items per Pack',
        'items_left_in_pack': 'Items Left',
        'pack_count': 'Pack Count',
        'expiry_date': 'Expiry Date',
        'storage_location': 'Storage Location',
        'threshold_value': 'Threshold Value',
        'vendor': 'Vendor',
        'vendor_country': 'Vendor Delivery Country',
        'vendor_city': 'Vendor Delivery City',
        'date_recorded': 'Date Recorded',
        'oem_temperature': 'Manufacturer Recommended Temperature',
        'temperature_unit': 'Temperature Unit',
        'country_of_origin': 'Country of Origin',
        'hazard_level': 'Hazard Level'
    }
    return InventoryItemViews.export_excel(
        request, project_name, Reagent, fields, 'reagents'
    )


@login_required
def export_reagent_txt(request, project_name):
    """Export reagents to text"""
    fields = {
        'name': 'Name',
        'product_code': 'Product Code',
        'items_per_pack': 'Items per Pack',
        'items_left_in_pack': 'Items Left',
        'pack_count': 'Pack Count',
        'expiry_date': 'Expiry Date',
        'storage_location': 'Storage Location',
        'threshold_value': 'Threshold Value',
        'vendor': 'Vendor',
        'vendor_country': 'Vendor Delivery Country',
        'vendor_city': 'Vendor Delivery City',
        'date_recorded': 'Date Recorded',
        'oem_temperature': 'Manufacturer Recommended Temperature',
        'temperature_unit': 'Temperature Unit',
        'country_of_origin': 'Country of Origin',
        'hazard_level': 'Hazard Level'
    }
    return InventoryItemViews.export_txt(
        request, project_name, Reagent, fields, 'reagents'
    )


@login_required
def get_reagent_info(request, id):
    """Get the info of a reagent"""
    try:
        reagent = Reagent.objects.get(id=id)

        # Verify user has access to this reagent's project
        if not (request.user == reagent.project.project_manager or 
                request.user in reagent.project.project_editors.all() or
                request.user in reagent.project.project_members.all()):
            return JsonResponse({'error': 'Unauthorized access'}, status=403)

        # Get MSDS info if exists
        msds_data = None
        if reagent.msds_files.exists():
            lastest_msds = reagent.msds_files.latest('upload_date')
            msds_data = {
                    'id': lastest_msds.id,
                    'filename': lastest_msds.original_filename,
                    'upload_date': lastest_msds.upload_date.strftime('%Y-%m-%d'),
                    'scan_result': lastest_msds.scan_result,
                    'download_url': reverse('download_msds', kwargs={'msds_id': lastest_msds.id}),
                    'verified': lastest_msds.is_verified
            }

        # Prepare the data to be sent back as a JSON response
        data = {
            'id': reagent.id,
            'name': clean_text_field(reagent.name),
            'product_code': clean_text_field(reagent.product_code),
            'items_per_pack': reagent.items_per_pack,
            'items_left_in_pack': reagent.items_left_in_pack,
            'pack_count': reagent.pack_count,
            'expiry_date': reagent.expiry_date.strftime('%Y-%m-%d') if reagent.expiry_date else None,
            'date_recorded': reagent.date_recorded.strftime('%Y-%m-%d'),
            'storage_location': clean_text_field(reagent.storage_location),
            'threshold_value': reagent.threshold_value,
            'oem_temperature': reagent.oem_temperature,
            'temperature_unit': reagent.temperature_unit,
            'vendor': reagent.vendor,
            'vendor_country': reagent.vendor_country,
            'vendor_city': reagent.vendor_city,
            'country_of_origin': reagent.country_of_origin,
            'hazard_level': reagent.hazard_level,
            'has_msds': reagent.msds_files.exists(),
            'current_msds': msds_data
        }

        return JsonResponse(data)

    except Reagent.DoesNotExist:
        return JsonResponse({'error': "Reagent not found"}, status=404)
    except Exception as e:
        security_logger.error(f"Get reagent info error: {str(e)}")
        return JsonResponse({'error': str(e)}, status=400)


# Equipment Views
@login_required
def equipment_(request, project_name):
    return InventoryItemViews.list_view(
        request, project_name, 'equipment_', Equipment, count_attr=False
    )


@login_required
def dashboard_equipment_(request, project_name):
    return InventoryItemViews.dashboard_view(
        request, project_name, 'dashboard_equipment_', Equipment
    )


@login_required
@ensure_csrf_cookie
def add_equipment_(request, project_name):
    if request.method != 'POST':
        return JsonResponse({'error': 'Invalid request method'}, status=405)

    project = get_object_or_404(Project, name=project_name)
    form = EquipmentForm(request.POST)
    if not form.is_valid():
        return JsonResponse({'errors': form.errors.get_json_data()}, status=400)

    equipment = form.save(commit=False)
    equipment.project = project
    equipment.status = {
        'Functional': 'operational',
        'Faulty': 'faulty',
    }.get(equipment.status, equipment.status)
    equipment.save()
    Log.objects.create(
        project=project,
        user=request.user,
        action=f'Added {equipment.name} to Equipment',
    )
    return JsonResponse({
        'success': True,
        'refresh': True,
        'id': equipment.pk,
        'name': equipment.name,
        'message': 'Equipment added successfully',
    })


@login_required
@ensure_csrf_cookie
def edit_equipment_(request, equipment_id):
    """Edit equipment with fault notification handling"""
    if request.method != 'POST':
        return JsonResponse({'error': "Invalid request method"}, status=405)

    try:
        equipment = get_object_or_404(Equipment, id=equipment_id)
        old_status = equipment.status
        old_values = {
            'name': equipment.name,
            'equip_id': equipment.equip_id,
            'serial_num': equipment.serial_num,
            'quantity': equipment.quantity,
            'status': old_status,
            'service_contract_start': equipment.service_contract_start,
            'service_contract_end': equipment.service_contract_end,
            'source': equipment.source,
            'vendor_country': equipment.vendor_country,
            'vendor_city': equipment.vendor_city,
            'donated_by': equipment.donated_by,
            'storage_location': equipment.storage_location
        }

        # Get new values from request
        new_values = {
            field: request.POST.get(field, getattr(equipment, field))
            for field in old_values.keys()
        }
        new_values['quantity'] = int(new_values['quantity'])

        # Check for status change to faulty
        new_status = new_values['status']
        new_status = {
            'Functional': 'operational',
            'Faulty': 'faulty',
        }.get(new_status, new_status)
        new_values['status'] = new_status
        status_changed_to_faulty = (
            new_status == 'faulty' and old_status != 'faulty'
        )

        # Update the equipment
        for field, value in new_values.items():
            setattr(equipment, field, value)
        equipment.save()

        # Send fault notification if needed
        if status_changed_to_faulty:
            threading.Thread(
                target=send_equipment_fault_notification,
                args=(equipment,)
            ).start()

        # Log changes
        changed_fields = [
            f"{field} (from '{old_values[field]}' to '{new_values[field]}')"
            for field in old_values if str(old_values[field]) != str(new_values[field])
        ]

        action = (f"{equipment.name} marked as faulty" if status_changed_to_faulty
                 else f"{equipment.name} updated: " + ", ".join(changed_fields) if changed_fields
                 else f"{equipment.name} details viewed (no changes)")

        Log.objects.create(
            project=equipment.project,
            user=request.user,
            action=action
        )

        return JsonResponse({
            'success': True,
            'refresh': bool(changed_fields),
            'id': equipment.id,
            **new_values
        })

    except Exception as e:
        security_logger.error(f"Edit equipment error: {str(e)}")
        return JsonResponse({'error': str(e)}, status=500)


@login_required
def delete_equipment(request, project_name, equipment_id):
    """Move equipment to trash"""
    return InventoryItemViews.delete_item(
        request, project_name, equipment_id, Equipment, TrashEquipment
    )


@login_required
def trash_equipment_(request, project_name):
    """View archived equipment for the current project."""
    try:
        project = get_object_or_404(Project, name=project_name)
        trash_items = TrashEquipment.objects.filter(project=project)

        context = {
            'project': project,
            'projects': get_user_projects(request.user),
            'trash_items': trash_items,
            'item_type': 'equipment_',
            **get_sidebar_urls(project_name)
        }
        return render(request, 'inventory/trash_equipment_.html', context)

    except Exception as e:
        security_logger.error(f"Trash consumables view error: {str(e)}")
        return JsonResponse({'error': str(e)}, status=500)


@login_required
def restore_equipment(request, project_name, trash_id):
    """Restore equipment from trash"""
    return InventoryItemViews.restore_item(
        request, project_name, trash_id, Equipment, TrashEquipment
    )


@login_required
def delete_trash_equipment(request, trash_id):
    """Permanently delete equipment from trash"""
    return InventoryItemViews.permanent_delete(request, trash_id, TrashEquipment)


@login_required
def empty_equipment_trash(request, project_name):
    """Empty equipment trash"""
    return InventoryItemViews.empty_trash(request, project_name, TrashEquipment)

@login_required
def export_equipment_csv(request, project_name):
    """Export equipment to CSV"""
    fields = {
        'name': 'Name',
        'equip_id': 'Equipment ID',
        'serial_num': 'Serial Number',
        'status': 'Status',
        'service_contract_start': 'Service Contract Start',
        'service_contract_end': 'Service Contract End',
        'storage_location': 'Storage Location',
        'vendor_country': 'Vendor Delivery Country',
        'vendor_city': 'Vendor Delivery City',
        'source': 'Vendor / Delivery Source',
        'donated_by': 'Donated By',
        'operating_temperature': 'Operating Temperature',
        'last_calibration_date': 'Last Calibration Date',
        'next_calibration_date': 'Next Calibration Date',
        'notes': 'Notes',
        'is_active': 'Is Active',
        'created_at': 'Created At',
        'updated_at': 'Updated At'
    }
    return InventoryItemViews.export_csv(
        request, project_name, Equipment, fields, 'equipments'
    )


@login_required
def export_equipment_excel(request, project_name):
    """Export equipment to Excel"""
    fields = {
        'name': 'Name',
        'equip_id': 'Equipment ID',
        'serial_num': 'Serial Number',
        'status': 'Status',
        'service_contract_start': 'Service Contract Start',
        'service_contract_end': 'Service Contract End',
        'storage_location': 'Storage Location',
        'vendor_country': 'Vendor Delivery Country',
        'vendor_city': 'Vendor Delivery City',
        'source': 'Vendor / Delivery Source',
        'donated_by': 'Donated By',
        'operating_temperature': 'Operating Temperature',
        'last_calibration_date': 'Last Calibration Date',
        'next_calibration_date': 'Next Calibration Date',
        'notes': 'Notes',
        'is_active': 'Is Active',
        'created_at': 'Created At',
        'updated_at': 'Updated At'
    }
    return InventoryItemViews.export_excel(
        request, project_name, Equipment, fields, 'equipments'
    )


@login_required
def export_equipemt_txt(request, project_name):
    """Export equipment to text"""
    fields = {
        'name': 'Name',
        'equip_id': 'Equipment ID',
        'serial_num': 'Serial Number',
        'status': 'Status',
        'service_contract_start': 'Service Contract Start',
        'service_contract_end': 'Service Contract End',
        'storage_location': 'Storage Location',
        'vendor_country': 'Vendor Delivery Country',
        'vendor_city': 'Vendor Delivery City',
        'source': 'Vendor / Delivery Source',
        'donated_by': 'Donated By',
        'operating_temperature': 'Operating Temperature',
        'last_calibration_date': 'Last Calibration Date',
        'next_calibration_date': 'Next Calibration Date',
        'notes': 'Notes',
        'is_active': 'Is Active',
        'created_at': 'Created At',
        'updated_at': 'Updated At'
    }
    return InventoryItemViews.export_txt(
        request, project_name, Equipment, fields, 'equipments'
    )


@login_required
def get_equipment_info(request, id):
    try:
        equipment = Equipment.objects.get(id=id)
        if not can_read_samples(request.user, equipment.project):
            return JsonResponse({'error': 'You do not have access to this project.'}, status=403)

        # Prepare the data to be sent back as a JSON response
        data = {
            'name': clean_text_field(equipment.name),
            'equip_id': clean_text_field(equipment.equip_id),
            'serial_num': clean_text_field(equipment.serial_num),
            'quantity': equipment.quantity,
            'donated_by': equipment.donated_by,
            'vendor_country': equipment.vendor_country,
            'vendor_city': equipment.vendor_city,
            'status': clean_text_field(equipment.status),
            'service_contract_start': equipment.service_contract_start,
            'service_contract_end': equipment.service_contract_end,
            'storage_location': clean_text_field(equipment.storage_location),
            'source': equipment.source,
            'operating_temperature': equipment.operating_temperature,
            'last_calibration_date': equipment.last_calibration_date,
            'next_calibration_date': equipment.next_calibration_date,
            'notes': equipment.notes,
            'is_active': equipment.is_active,
            'created_at': equipment.created_at,
            'updated_at': equipment.created_at
        }

        return JsonResponse(data)

    except Equipment.DoesNotExist:
        return JsonResponse({'error': 'Equipment not found'}, status=404)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=400)


def send_equipment_fault_notification(equipment):
    """Send notification about faulty equipment to relevant team members"""
    try:
        # Get recipients - project manager, editors, and members
        recipients = set()
        recipients.add(equipment.project.project_manager.email)
        recipients.update(editor.email for editor in equipment.project.project_editors.all())
        recipients.update(member.email for member in equipment.project.project_members.all())

        # Prepare context
        context = {
            'equipment': equipment,
            'project': equipment.project,
            'type': 'equipment'
        }

        # Use our centralized email function
        send_email_notification(
            subject=f"Faulty Equipment: {equipment.name}",
            template='inventory/non_functional_equipment_email_template.html',
            context=context,
            recipient_list=list(recipients)
        )
    except Exception as e:
        security_logger.error(f"Failed to send equipment fault notification: {str(e)}")


def get_storage_for_user(user, project):
    """Get all storage items available to a user based on their project manager"""
    # Get the effective project manager for this user
    effective_manager = user

    # If user is not a project manager, use their project's manager
    if not user.profile.managed_projects.exists() and project:
        effective_manager = project.project_manager

    # Get all projects managed by this manager
    managed_projects = Project.objects.filter(project_manager=effective_manager, is_active=True)

    # Get storage from all these projects
    shelves = Shelf.objects.filter(project__in=managed_projects)
    racks = Rack.objects.filter(project__in=managed_projects)
    boxes = Box.objects.filter(project__in=managed_projects)

    return {
        'shelves': shelves,
        'racks': racks,
        'boxes': boxes
    }


# Sample Views
@login_required
def samples(request, project_name):
    """List project samples together with reusable metadata field names."""
    project = get_object_or_404(Project, name=project_name)
    if not can_read_samples(request.user, project):
        return JsonResponse({'error': 'You do not have access to this project.'}, status=403)
    records = sample_queryset().filter(project=project, is_active=True)
    canonical_keys = {}
    for metadata in records.values_list('metadata', flat=True):
        for key in metadata:
            canonical_keys.setdefault(key.casefold(), key)
    storage = get_storage_for_user(request.user, project)
    page = Paginator(records, 50).get_page(request.GET.get('page'))
    return render(request, 'inventory/samples.html', {
        'project': project, 'projects': get_user_projects(request.user),
        'samples': page, 'page_obj': page, 'user': request.user,
        'shelves': storage['shelves'], 'racks': storage['racks'], 'boxes': storage['boxes'],
        'metadata_keys': sorted(canonical_keys.values(), key=str.casefold),
        'current_date': timezone.localdate(),
        'low_stock_alerts': get_low_stock_alerts(project),
        **get_sidebar_urls(project_name),
    })


@login_required
def dashboard_samples(request, project_name):
    return InventoryItemViews.dashboard_view(
        request, project_name, 'dashboard_samples', Sample
    )


@login_required
@require_POST
@ensure_csrf_cookie
def edit_sample(request, sample_id):
    sample = get_object_or_404(sample_queryset(), pk=sample_id)
    if not can_edit_samples(request.user, sample.project):
        return JsonResponse({'error': 'Only the project manager or an editor can edit samples.'}, status=403)
    try:
        with transaction.atomic():
            sample = sample_queryset().select_for_update().get(pk=sample.pk)
            was_low = is_low_stock(sample)
            prepare_sample(request.POST, sample.project, sample)
            box = resolve_sample_box(request.POST, sample.project)
            sample.save()
            save_sample_location(sample, request.POST, box)
            Log.objects.create(project=sample.project, user=request.user,
                               action=f'Updated sample {sample.sample_id}')
        send_low_stock_notification(sample, was_low=was_low)
        return JsonResponse({'success': True, 'refresh': True,
                             'low_stock_alert': is_low_stock(sample) and not was_low,
                             **serialize_sample(sample)})
    except ValidationError as exc:
        return JsonResponse({'error': '; '.join(exc.messages), 'errors': handle_validation_error(exc)}, status=400)
    except IntegrityError:
        return JsonResponse({'error': 'A sample with this identifier or barcode already exists.'}, status=400)


@login_required
@require_POST
def delete_sample(request, project_name, sample_id):
    project = get_object_or_404(Project, name=project_name)
    if not can_edit_samples(request.user, project):
        return JsonResponse({'error': 'Only the project manager or an editor can archive samples.'}, status=403)
    sample = get_object_or_404(sample_queryset(), pk=sample_id, project=project)
    archive_sample(sample, request.user)
    return JsonResponse({'success': True, 'refresh': True, 'message': 'Sample moved to trash.'})


@login_required
def trash_samples(request, project_name):
    project = get_object_or_404(Project, name=project_name)
    if not can_read_samples(request.user, project):
        return JsonResponse({'error': 'You do not have access to this project.'}, status=403)
    return render(request, 'inventory/trash_samples.html', {
        'project': project, 'trash_items': TrashSample.objects.filter(project=project),
        'item_type': 'samples', 'projects': get_user_projects(request.user),
        **get_sidebar_urls(project_name),
    })


@login_required
@require_POST
def restore_sample(request, project_name, trash_id):
    project = get_object_or_404(Project, name=project_name)
    if not can_edit_samples(request.user, project):
        return JsonResponse({'error': 'Only the project manager or an editor can restore samples.'}, status=403)
    archived = get_object_or_404(TrashSample, pk=trash_id, project=project)
    try:
        sample = restore_archived_sample(archived, request.user)
        return JsonResponse({'success': True, 'refresh': True, 'id': sample.pk,
                             'message': 'Sample restored from trash.'})
    except ValidationError as exc:
        return JsonResponse({'error': '; '.join(exc.messages)}, status=400)
    except IntegrityError:
        return JsonResponse({'error': 'An active sample already uses this identifier or barcode.'}, status=400)


@login_required
def delete_trash_sample(request, trash_id):
    """Permanently delete sample from trash"""
    return InventoryItemViews.permanent_delete(request, trash_id, TrashSample)


@login_required
def empty_sample_trash(request, project_name):
    """Empty sample trash"""
    return InventoryItemViews.empty_trash(request, project_name, TrashSample)


@login_required
@require_POST
@ensure_csrf_cookie
def retrieve_sample(request, sample_id):
    return _change_sample_volume(request, sample_id, withdraw=True)


@login_required
@require_POST
@ensure_csrf_cookie
def restock_sample(request, sample_id):
    return _change_sample_volume(request, sample_id, withdraw=False)


def _change_sample_volume(request, sample_id, withdraw):
    sample = get_object_or_404(sample_queryset(), pk=sample_id)
    if not can_read_samples(request.user, sample.project):
        return JsonResponse({'error': 'You do not have access to this project.'}, status=403)
    try:
        amount = Decimal(request.POST.get('amount', '0'))
        if not amount.is_finite() or amount <= 0:
            raise ValidationError('Amount must be a positive number.')
        with transaction.atomic():
            sample = sample_queryset().select_for_update().get(pk=sample.pk)
            was_low = is_low_stock(sample)
            if withdraw and amount > sample.volume:
                raise ValidationError('Not enough sample volume available.')
            sample.volume += -amount if withdraw else amount
            sample.save(update_fields=['volume'])
            action = f'{amount} {sample.volume_unit} of sample {sample.sample_id} ' + ('withdrawn' if withdraw else 'returned')
            Log.objects.create(project=sample.project, user=request.user, action=action)
        send_low_stock_notification(sample, was_low=was_low)
        return JsonResponse({'success': True, 'refresh': True, 'message': action,
                             'low_stock_alert': is_low_stock(sample) and not was_low,
                             **serialize_sample(sample)})
    except (InvalidOperation, ValueError):
        return JsonResponse({'error': 'Amount must be a positive number.'}, status=400)
    except ValidationError as exc:
        return JsonResponse({'error': '; '.join(exc.messages)}, status=400)


@login_required
@require_GET
def export_sample_csv(request, project_name):
    return _export_samples(request, project_name, 'csv')


@login_required
@require_GET
def export_sample_excel(request, project_name):
    return _export_samples(request, project_name, 'xlsx')


@login_required
@require_GET
def export_sample_txt(request, project_name):
    return _export_samples(request, project_name, 'txt')


def _export_samples(request, project_name, file_format):
    project = get_object_or_404(Project, name=project_name)
    if not can_edit_samples(request.user, project):
        return JsonResponse({'error': 'Only the project manager or an editor can export samples.'}, status=403)
    headers, rows = sample_export_rows(project)
    if file_format == 'xlsx':
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = 'Samples'
        sheet.append(headers)
        for row in rows:
            sheet.append(row)
        for row in sheet:
            for cell in row:
                if isinstance(cell.value, str):
                    cell.data_type = 's'
        sheet.freeze_panes = 'A2'
        sheet.auto_filter.ref = sheet.dimensions
        response = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        workbook.save(response)
    elif file_format == 'csv':
        response = HttpResponse(content_type='text/csv; charset=utf-8')
        writer = csv.writer(response)
        writer.writerow(headers)
        writer.writerows([[csv_literal(value) for value in row] for row in rows])
    else:
        response = HttpResponse(content_type='text/plain; charset=utf-8')
        lines = []
        for row in rows:
            lines.extend(f'{header}: {value if value is not None else ""}' for header, value in zip(headers, row))
            lines.append('')
        response.write('\n'.join(lines))
    response['Content-Disposition'] = f'attachment; filename="samples.{file_format}"'
    Log.objects.create(project=project, user=request.user,
                       action=f'Exported sample inventory with metadata to {file_format.upper()}')
    return response


@login_required
@require_POST
@ensure_csrf_cookie
def add_sample(request, project_name):
    project = get_object_or_404(Project, name=project_name)
    if not can_read_samples(request.user, project):
        return JsonResponse({'error': 'You do not have access to this project.'}, status=403)
    try:
        with transaction.atomic():
            sample = prepare_sample(request.POST, project)
            box = resolve_sample_box(request.POST, project)
            sample.save()
            save_sample_location(sample, request.POST, box, creating=True)
            Log.objects.create(project=project, user=request.user,
                               action=f'Added sample {sample.sample_id}')
        send_low_stock_notification(sample)
        return JsonResponse({'success': True, 'refresh': True,
                             'message': 'Sample added successfully.',
                             'low_stock_alert': is_low_stock(sample),
                             **serialize_sample(sample)})
    except ValidationError as exc:
        return JsonResponse({'error': '; '.join(exc.messages), 'errors': handle_validation_error(exc)}, status=400)
    except IntegrityError:
        return JsonResponse({'error': 'A sample with this identifier or barcode already exists.'}, status=400)


@login_required
def get_storage_options(request, project_name):
    """Get storage hierarchy options across all manager's projects"""
    try:
        project = get_object_or_404(Project, name=project_name)
        storage_options = get_storage_for_user(request.user, project)

        shelves = storage_options['shelves'].values('id', 'name', 'location_code', 'project__name')
        racks = storage_options['racks'].values('id', 'name', 'location_code', 'shelf_id', 'project__name')
        boxes = storage_options['boxes'].values('id', 'name', 'location_code', 'rack_id', 'project__name')

        return JsonResponse({
            'shelves': list(shelves),
            'racks': list(racks),
            'boxes': list(boxes)
        })

    except Exception as e:
        security_logger.error(f"Get storage options error: {str(e)}")
        return JsonResponse({'error': str(e)}, status=500)


@login_required
@require_POST
def create_shelf(request, project_name):
    """Create a new shelf"""
    try:
        project = get_object_or_404(Project, name=project_name)
        name = clean_text_field(request.POST.get('name'))
        location_code = clean_text_field(request.POST.get('location_code'))
        capacity = clean_text_field(request.POST.get('capacity'))
        notes = clean_text_field(request.POST.get('notes'))

        shelf = Shelf.objects.create(
            project=project,
            name=name,
            location_code=location_code,
            capacity=capacity,
            notes=notes
        )

        return JsonResponse({
            'success': True,
            'id': shelf.id,
            'name': shelf.name,
            'location_code': shelf.location_code,
            'capacity': shelf.capacity
        })

    except IntegrityError:
        return JsonResponse({'error': 'A shelf with this name or location code already exists'}, status=400)
    except Exception as e:
        security_logger.error(f"Create shelf error: {str(e)}")
        return JsonResponse({'error': str(e)}, status=500)


@login_required
@require_POST
def create_rack(request, shelf_id):
    """Create a new rack"""
    try:
        shelf = get_object_or_404(Shelf, name=shelf_id)
        name = clean_text_field(request.POST.get('name'))
        capacity = clean_text_field(request.POST.get('capacity'))
        notes = clean_text_field(request.POST.get('notes'))

        rack = Rack.objects.create(
            project=shelf.project,
            shelf=shelf,
            name=name,
            capacity=capacity,
            notes=notes
        )

        return JsonResponse({
            'success': True,
            'id': rack.id,
            'name': rack.name,
            'capacity': rack.capacity
        })

    except IntegrityError:
        return JsonResponse({'error': 'A rack with this name already exists'}, status=400)
    except Exception as e:
        security_logger.error(f"Create rack error: {str(e)}")
        return JsonResponse({'error': str(e)}, status=500)


@login_required
@require_POST
def create_box(request, rack_id):
    """Create a new box"""
    try:
        rack = get_object_or_404(Rack, name=rack_id)
        name = clean_text_field(request.POST.get('name'))
        row_count = clean_text_field(request.POST.get('row_count'))
        column_count = clean_text_field(request.POST.get('column_count'))
        notes = clean_text_field(request.POST.get('notes'))

        box = Box.objects.create(
            project=rack.project,
            rack=rack,
            name=name,
            row_count=row_count,
            column_count=column_count,
            notes=notes
        )

        return JsonResponse({
            'success': True,
            'id': box.id,
            'name': box.name,
            'row_count': box.row_count,
            'column_count': box.column_count
        })

    except IntegrityError:
        return JsonResponse({'error': 'A box with this name already exists'}, status=400)
    except Exception as e:
        security_logger.error(f"Create box error: {str(e)}")
        return JsonResponse({'error': str(e)}, status=500)


@login_required
@require_GET
def get_sample_info(request, id):
    sample = get_object_or_404(sample_queryset(), pk=id)
    if not can_read_samples(request.user, sample.project):
        return JsonResponse({'error': 'You do not have access to this project.'}, status=403)
    return JsonResponse(serialize_sample(sample))


@login_required
@ensure_csrf_cookie
def sample_metadata(request, project_name, sample_id):
    if request.method not in ('GET', 'POST'):
        return JsonResponse({'error': 'Use GET to view metadata or POST to save it.'}, status=405)
    project = get_object_or_404(Project, name=project_name)
    if not can_read_samples(request.user, project):
        return JsonResponse({'error': 'You do not have access to this project.'}, status=403)
    sample = get_object_or_404(Sample, pk=sample_id, project=project)
    if request.method == 'POST':
        if not can_edit_samples(request.user, project):
            return JsonResponse({'error': 'Only the project manager or an editor can edit sample metadata.'}, status=403)
        try:
            if 'metadata' not in request.POST:
                raise ValidationError('Provide the metadata fields to save.')
            metadata = normalize_sample_metadata(request.POST['metadata'])
            with transaction.atomic():
                sample = Sample.objects.select_for_update().get(pk=sample.pk)
                sample.metadata = metadata
                sample.save(update_fields=['metadata'])
                Log.objects.create(project=project, user=request.user,
                                   action=f'Updated metadata for sample {sample.sample_id}')
        except ValidationError as exc:
            return JsonResponse({'error': '; '.join(exc.messages)}, status=400)
    return JsonResponse({'success': True, 'id': sample.pk, 'sample_id': sample.sample_id,
                         'metadata': sample.metadata})


# MSDS Views
def handle_msds_upload(uploaded_file, reagent, user):
    """Helper function for handling upload of new MSDS file"""
    try:
        # Check for duplicate files
        # if MSDSFile.objects.filter(file_hash=file_hash, reagent=reagent).exists():
        #    raise ValidationError('This MSDS file already exists for this reagent')

        # Create temporary file for scanning
        with tempfile.NamedTemporaryFile(delete=False) as tmp_file:
            for chunk in uploaded_file.chunks():
                tmp_file.write(chunk)
            tmp_path = tmp_file.name

        # Start virus scan synchronously
        try:
            if settings.CLAMAV_ENABLED:
                cd = pyclamd.ClamdUnixSocket(settings.CLAMAV_SOCKET)
                scan_result = cd.scan_file(tmp_path)

                if scan_result is not None:
                    os.unlink(tmp_path)  # Clean up temp file
                    virus_name = scan_result.get(tmp_path, 'Unknown virus')
                    security_logger.warning(
                            f"Virus detected in uploaded MSDS: {virus_name}",
                            extra={'reagent_id': reagent.id, 'file_name': uploaded_file.name}
                    )
                    raise ValidationError(
                        f'Virus detected: {virus_name}. File not saved.'
                    )
        except Exception as e:
            os.unlink(tmp_path)  # Cleanup temp file on error
            security_logger.error(
                    f"Virus scan failed: {str(e)}",
                    extra={'reagent_id': reagent.id, 'file_name': uploaded_file.name}
            )
            if settings.DEBUG:
                pass    # In dev, allow bypassing scan errors
            else:
                raise ValidationError(
                    'Virus scan failed. Please try again or contact support.'
                )

        # Delete old MSDS if exists
        reagent.msds_files.all().delete()

        # Create MSDS record after passing checks
        msds_file = MSDSFile(
                reagent=reagent,
                uploaded_by=user,
                scan_result='clean'
        )

        # Temporarily bypass to get PK (bypasses validation since no file)
        msds_file.save()

        # Now attach file
        msds_file.file = uploaded_file
        msds_file.full_clean()  # Explicit Validation

        # Include metadata
        msds_file.original_filename = uploaded_file.name
        msds_file.file_size = uploaded_file.size
        msds_file.file_hash = msds_file.calculate_file_hash()

        # Save again with all data(meta)
        msds_file.save()

        # Clean up temp file
        os.unlink(tmp_path)

        msds_log = Log.objects.create(
                project=reagent.project,
                user=user,
                action=f'Uploaded MSDS for {reagent.name}'
        )

    except ValidationError as e:
        # Delete the object if validation fails
        msds_file.delete()
        msds_log.delete()
        raise e
    except Exception as e:
        security_logger.error(f'Error in MSDS upload: {str(e)}')
        return JsonResponse({'Error': "Oops, something went wrong"})


@login_required
@csrf_exempt
def upload_msds(request, project_name, reagent_id):
    """Upload new MSDS file with proper virus scanning flow"""
    if request.method != 'POST':
        return JsonResponse({'error': "Invalid request method"}, status=405)

    try:
        reagent = get_object_or_404(Reagent, id=reagent_id, project__name=project_name)
        uploaded_file = request.FILES.get('msds_file')

        if not uploaded_file:
            return JsonResponse({'error': "No file provided"}, status=400)

        # 1. Validate file size first (quick check)
        if uploaded_file.size > 5 * 1024 * 1024:  # 5MB limit
            return JsonResponse({'error': 'File size exceeds 5MB limit'}, status=400)

        # 2. Validate PDF structure (without saving)
        try:
            # Read the file into memory for validation
            file_content = uploaded_file.read()
            reader = PdfReader(io.BytesIO(file_content))
            if len(reader.pages) == 0:
                return JsonResponse({'error': "PDF appears to be empty"}, status=400)
        except PdfReadError:
            return JsonResponse({'error': "Invalid PDF file"}, status=400)
        finally:
            uploaded_file.seek(0)  # Reset file pointer

        # 3. Calculate file hash for deduplication
        file_hash = hashlib.sha256(file_content).hexdigest()

        # Check for duplicate files
        if MSDSFile.objects.filter(file_hash=file_hash, reagent=reagent).exists():
            return JsonResponse({'error': 'This MSDS file already exists for this reagent'}, status=400)

        # 4. Create temporary file for scanning
        with tempfile.NamedTemporaryFile(delete=False) as tmp_file:
            for chunk in uploaded_file.chunks():
                tmp_file.write(chunk)
            tmp_path = tmp_file.name

        # 5. Start virus scan synchronously (for immediate feedback)
        try:
            if settings.CLAMAV_ENABLED:
                cd = pyclamd.ClamdUnixSocket(settings.CLAMAV_SOCKET)
                scan_result = cd.scan_file(tmp_path)

                if scan_result is not None:
                    os.unlink(tmp_path)  # Clean up temp file
                    virus_name = scan_result.get(tmp_path, 'Unknown virus')
                    security_logger.warning(
                        f"Virus detected in uploaded MSDS: {virus_name}",
                        extra={'reagent_id': reagent_id, 'file_name': uploaded_file.name}
                    )
                    return JsonResponse({
                        'error': f'Virus detected: {virus_name}. File not saved.',
                        'infected': True
                    }, status=400)
        except Exception as e:
            os.unlink(tmp_path)  # Clean up temp file on error
            security_logger.error(
                f"Virus scan failed: {str(e)}",
                extra={'reagent_id': reagent_id, 'file_name': uploaded_file.name}
            )
            if settings.DEBUG:
                # In development, allow bypassing scan errors
                pass
            else:
                return JsonResponse({
                    'error': 'Virus scan failed. Please try again or contact support.',
                    'scan_error': True
                }, status=500)

        # 6. Only after passing all checks, create the MSDS record
        msds_file = MSDSFile.objects.create(
            reagent=reagent,
            uploaded_by=request.user,
            original_filename=uploaded_file.name,
            file_size=uploaded_file.size,
            file_hash=file_hash,
            scan_result='clean'  # Mark as clean since we scanned synchronously
        )

        # 7. Save the file to the model's file field
        with open(tmp_path, 'rb') as clean_file:
            msds_file.file.save(uploaded_file.name, File(clean_file))

        # 8. Clean up temp file
        os.unlink(tmp_path)

        Log.objects.create(
            project=reagent.project,
            user=request.user,
            action=f'Uploaded MSDS for {reagent.name}'
        )

        return JsonResponse({
            'success': True,
            'refresh': True,
            'message': 'MSDS uploaded successfully',
            'msds_id': msds_file.id
        })

    except Exception as e:
        security_logger.error(f"MSDS upload error: {str(e)}")
        return JsonResponse({'error': str(e)}, status=500)


@login_required
def reagent_msds_files(request, project_name, reagent_id):
    """Get the MSDS file for a reagent"""
    try:
        reagent = get_object_or_404(Reagent, id=reagent_id, project__name=project_name)
        msds_files = reagent.msds_files.all().values(
            'id',
            'original_filename',
            'uploaded_by',
            'upload_date',
            'scan_result'
        )

        # Convert to list and add download URL
        msds_files_list = []
        for msds in msds_files:
            msds_files_list.append({
                'id': msds['id'],
                'filename': msds['original_filename'],
                'uploaded_by': msds['uploaded_by'],
                'upload_date': msds['upload_date'].strftime('%Y-%m-%d %H:%M'),
                'scan_result': msds['scan_result'],
                'download_url': reverse('download_msds', kwargs={'msds_id': msds['id']})
            })

        return JsonResponse({
            'msds_files': msds_files_list
        })

    except Exception as e:
        security_logger.error(f"MSDS files view error: {str(e)}")
        return JsonResponse({'error': str(e)}, status=500)


@login_required
def download_msds(request, msds_id):
    """Download MSDS file"""
    msds = get_object_or_404(MSDSFile, id=msds_id)

    # Verify user has access to this MSDS file's project
    if not (request.user == msds.reagent.project.project_manager or 
            request.user in msds.reagent.project.project_editors.all() or
            request.user in msds.reagent.project.project_members.all()):
        return JsonResponse({'error': 'Unauthorized access'}, status=403)

    if not msds.file:
        return JsonResponse({'error': 'File not found'}, status=404)

    response = HttpResponse(msds.file, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{msds.original_filename}"'
    response['X-Content-Type-Options'] = 'nosniff'

    Log.objects.create(
            project=msds.reagent.project,
            user=request.user,
            action=f"Downloaded MSDS file {msds.original_filename} for {msds.reagent.name}"
    )
    return response


@login_required
def delete_msds(request, msds_id):
    """Delete MSDS file"""
    if request.method != 'POST':
        return JsonResponse({'error': "Invalid request method"}, status=405)

    try:
        msds = get_object_or_404(MSDSFile, id=msds_id)

        # Check permissions
        if not (request.user == msds.reagent.project.project_manager or 
                request.user in msds.reagent.project.project_editors.all()):
            security_logger.error(f"User {request.user.first_name} {request.user.last_name} tried to delete this MSDS file {msds.original_filename}")
            return JsonResponse({
                'error': "Unauthorized",
                'message': "You do not have the permission to perform this operation"
            }, status=403)

        msds.delete()

        Log.objects.create(
            project=msds.reagent.project,
            user=request.user,
            action=f'Deleted MSDS file {msds.original_filename} for {msds.reagent.name}'
        )

        return JsonResponse({
            'success': True,
            'message': 'MSDS file deleted successfully'
        })

    except Exception as e:
        security_logger.error(f"Delete MSDS error: {str(e)}")
        return JsonResponse({'error': str(e)}, status=500)


def msds_upload_path(instance, filename):
    """Generate secure path for MSDS files with user/project context"""
    user_id = instance.uploaded_by.id if instance.uploaded_by else 'anonymous'
    project_id = instance.reagent.project.id
    ext = filename.split('.')[-1].lower()

    # Secure filename with UUID and original extension
    unique_filename = f"{uuid.uuid4()}.{ext}"

    return os.path.join(
        'private', 'msds_files',
        f'project_{project_id}',
        f'user_{user_id}',
        unique_filename
    )


@login_required
def bulk_export_reagents(request, project_name):
    """Export selected reagents to CSV"""
    try:
        project = get_object_or_404(Project, name=project_name)

        # Get selected reagent IDs from query parameters
        reagent_ids = request.GET.getlist('ids')

        if not reagent_ids:
            return JsonResponse({'error': 'No reagents selected for export'}, status=400)

        # Get reagents with permission check
        reagents = Reagent.objects.filter(
            id__in=reagent_ids,
            project=project,
            is_active=True
        )

        # Verify user has access to all selected reagents
        if not reagents[0].can_access(request.user):
            return JsonResponse({'error': 'Unauthorized access to some reagents'}, status=403)

        # Create CSV response
        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = f'attachment; filename="reagents_export_{datetime.now().strftime("%Y%m%d_%H%M%S")}.csv"'

        writer = csv.writer(response)

        # Write header
        writer.writerow([
            'Name', 'Product Code', 'Items Per Pack', 'Items Left in Pack',
            'Pack Count', 'Expiry Date', 'Storage Location', 'Storage Condition',
            'Optimal Temperature', 'Vendor', 'Country of Origin', 'Hazard Level',
            'Threshold Value', 'Notes'
        ])

        # Write data
        for reagent in reagents:
            writer.writerow([
                reagent.name,
                reagent.product_code,
                reagent.items_per_pack,
                reagent.items_left_in_pack,
                reagent.pack_count,
                reagent.expiry_date.strftime('%Y-%m-%d') if reagent.expiry_date else '',
                reagent.storage_location,
                reagent.cold_storage,
                f"{reagent.oem_temperature}°{reagent.temperature_unit}" if reagent.oem_temperature else '',
                reagent.vendor,
                reagent.country_of_origin,
                reagent.hazard_level,
                reagent.threshold_value,
                reagent.notes
            ])

        Log.objects.create(
            project=project,
            user=request.user,
            action=f'Exported {len(reagent_ids)} reagents to CSV'
        )

        return response

    except Exception as e:
        security_logger.error(f"Bulk export error: {str(e)}")
        return JsonResponse({'error': str(e)}, status=500)


@login_required
@require_POST
def bulk_delete_reagents(request, project_name):
    """Bulk delete reagents endpoint"""
    try:
        reagent_ids = request.POST.getlist('reagent_ids')
        project = get_object_or_404(Project, name=project_name)

        if not reagent_ids:
            return JsonResponse({'error': 'No reagents selected for deletion'}, status=400)

        reagents = Reagent.objects.filter(
            id__in=reagent_ids, 
            project=project,
            is_active=True
        )

        if reagents.filter(Q(stock_offers__isnull=False) | Q(received_loans__isnull=False)).exists():
            return JsonResponse({
                'error': 'Some selected items are linked to Borrow & Loan history and must remain in inventory.',
            }, status=400)

        # Verify user has permission to delete each reagent
        if reagents[0].is_just_member(request.user):
            return JsonResponse({'error': 'Unauthorized access to perform this operation'}, status=403)

        deleted_count = 0
        for reagent in reagents:
            # Move to trash
            trash_data = {
                'original_id': reagent.id,
                'project': reagent.project,
                'name': reagent.name,
                'product_code': reagent.product_code,
                'items_per_pack': reagent.items_per_pack,
                'items_left_in_pack': reagent.items_left_in_pack,
                'pack_count': reagent.pack_count,
                'expiry_date': reagent.expiry_date,
                'date_recorded': reagent.date_recorded,
                'cold_storage': reagent.cold_storage,
                'oem_temperature': reagent.oem_temperature,
                'temperature_unit': reagent.temperature_unit,
                'vendor': reagent.vendor,
                'vendor_country': reagent.vendor_country,
                'vendor_city': reagent.vendor_city,
                'country_of_origin': reagent.country_of_origin,
                'threshold_value': reagent.threshold_value,
                'storage_location': reagent.storage_location,
                'deleted_by': request.user
            }

            TrashReagent.objects.create(**trash_data)
            reagent.delete()
            deleted_count += 1

        Log.objects.create(
            project=project,
            user=request.user,
            action=f'Bulk deleted {deleted_count} reagents'
        )

        return JsonResponse({
            'success': True,
            'deleted_count': deleted_count,
            'total_selected': len(reagent_ids),
            'message': f'Successfully deleted {deleted_count} out of {len(reagent_ids)} selected reagents'
        })

    except Exception as e:
        security_logger.error(f"Bulk delete error: {str(e)}")
        return JsonResponse({'error': str(e)}, status=500)
