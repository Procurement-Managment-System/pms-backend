"""Private signature and purchase-order signing actions."""
from decimal import Decimal, InvalidOperation
from io import BytesIO
from zipfile import ZipFile

from django.contrib.auth import get_user_model
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from openpyxl import load_workbook
from openpyxl.drawing.image import Image as WorkbookImage
from PIL import Image
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from audit.models import AuditLog
from audit.services import record_audit
from core.permissions import CanAccessFinance, CanAccessProcurement, IsInternalUser, IsStoreManager
from notifications.services import notify_user, notify_users
from .models import PurchaseOrder, StaffSignature
from .purchase_order_template import purchase_order_workbook
from .serializers import PurchaseOrderSerializer


def cfo(user):
    return bool(user.is_authenticated and user.is_active and IsInternalUser().has_permission(type('Request', (), {'user': user})(), None)
                and user.groups.filter(name__iregex=r'^(cfo|chief financial officer)$').exists())


def can_read(user, order, request):
    return (CanAccessProcurement().has_permission(request, None)
            or (cfo(user) and order.delivery_status == 'SENT')
            or (CanAccessFinance().has_permission(request, None)
                and order.signing_state == 'SIGNED' and order.delivery_status == 'SENT'
                and user.pk in order.distribution_recipient_ids)
            or (IsStoreManager().has_permission(request, None)
                and order.delivery_status == 'SENT'
                and (order.signing_state == 'UNSIGNED' or user.pk in order.distribution_recipient_ids)))


def notify_roles(roles, title, message, order):
    users = get_user_model().objects.filter(is_active=True, groups__name__iregex=roles).distinct()
    notify_users(users, event='general', title=title, message=message, related=order)


class StaffSignatureView(APIView):
    permission_classes = [IsAuthenticated, IsInternalUser]

    def get(self, request):
        return Response({'configured': StaffSignature.objects.filter(user=request.user).exists()})

    def put(self, request):
        if not (CanAccessProcurement().has_permission(request, self) or cfo(request.user)):
            raise PermissionDenied('Only procurement and CFO accounts can set a purchase-order signature.')
        uploaded = request.FILES.get('signature')
        if not uploaded or uploaded.size > 1024 * 1024:
            raise ValidationError({'signature': 'Choose a PNG or JPEG image up to 1 MB.'})
        try:
            image = Image.open(uploaded)
            if image.format not in ('PNG', 'JPEG') or image.width * image.height > 4000000:
                raise ValueError('Invalid image')
            image.load()
            image.thumbnail((1200, 400))
            output = BytesIO()
            image.convert('RGBA').save(output, format='PNG')
        except Exception:
            raise ValidationError({'signature': 'Choose a valid PNG or JPEG signature image.'})
        StaffSignature.objects.update_or_create(user=request.user, defaults={'image': output.getvalue()})
        record_audit(action=AuditLog.Action.UPDATE, module='requisitions', request=request, instance=request.user, details='Purchase-order signature updated.')
        return Response({'configured': True})


class PurchaseOrderRecipientsView(APIView):
    permission_classes = [CanAccessProcurement]

    def get(self, request):
        users = get_user_model().objects.filter(is_active=True, groups__name__iregex=r'^(store manager|finance|finance officer)$').exclude(email='').prefetch_related('groups').distinct().order_by('username')
        results = []
        for user in users:
            groups = {group.name.lower() for group in user.groups.all()}
            roles = [role for role, names in (('store', {'store manager'}), ('finance', {'finance', 'finance officer'})) if groups & names]
            results.append({'id': user.pk, 'name': user.get_full_name() or user.get_username(), 'email': user.email, 'roles': roles})
        return Response(results)


class PurchaseOrderDocumentView(APIView):
    permission_classes = [IsAuthenticated, IsInternalUser]

    def get(self, request, pk):
        order = get_object_or_404(PurchaseOrder, pk=pk)
        if not can_read(request.user, order, request):
            raise PermissionDenied()
        from .purchase_order_pdf import purchase_order_pdf
        response = HttpResponse(purchase_order_pdf(order), content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="{order.reference}.pdf"'
        return response

    def put(self, request, pk):
        if not CanAccessProcurement().has_permission(request, self):
            raise PermissionDenied()
        uploaded = request.FILES.get('document')
        if not uploaded or not uploaded.name.lower().endswith('.xlsx') or uploaded.size > 5 * 1024 * 1024:
            raise ValidationError({'document': 'Choose a completed XLSX template up to 5 MB.'})
        data = uploaded.read()
        try:
            with ZipFile(BytesIO(data)) as archive:
                if sum(info.file_size for info in archive.infolist()) > 20 * 1024 * 1024:
                    raise ValueError('Workbook too large')
            workbook = load_workbook(BytesIO(data), keep_links=False)
            if workbook.sheetnames != ['Purchase order']:
                raise ValueError('Unexpected worksheets')
            sheet = workbook['Purchase order']
            if sheet.max_row > 1000 or sheet.max_column > 7:
                raise ValueError('Unexpected workbook dimensions')
            if any(cell.data_type == 'f' for row in sheet.iter_rows() for cell in row):
                raise ValueError('Formulas are not allowed')
            sheet._images.clear()
        except Exception:
            raise ValidationError({'document': 'The uploaded file is not a valid purchase-order template.'})
        with transaction.atomic():
            order = get_object_or_404(PurchaseOrder.objects.select_for_update(), pk=pk)
            if order.signing_state != 'UNSIGNED' or order.delivery_status == 'SENT':
                raise ValidationError({'document': 'The document cannot be changed after it is sent for signing or signed.'})
            if sheet['F3'].value != order.reference or sheet['C5'].value != order.supplier_name:
                raise ValidationError({'document': 'The order reference and supplier must match this order.'})
            if str(sheet['C6'].value or '') != order.supplier_address or str(sheet['C7'].value or '') != order.department_name:
                raise ValidationError({'document': 'The supplier address and department must match this order.'})
            try:
                for index, line in enumerate(order.lines, 13):
                    if (str(sheet.cell(index, 2).value or '') != line['name'] or
                        Decimal(str(sheet.cell(index, 4).value)) != Decimal(str(line['quantity'])) or
                        str(sheet.cell(index, 5).value or '') != str(line.get('unit', '')) or
                        Decimal(str(sheet.cell(index, 6).value)) != Decimal(str(line['unit_price'])) or
                        Decimal(str(sheet.cell(index, 7).value)) != Decimal(str(line['total']))):
                        raise ValueError('Order lines changed')
                total_row = 13 + len(order.lines)
                if Decimal(str(sheet.cell(total_row, 7).value)) != order.total:
                    raise ValueError('Total changed')
            except (InvalidOperation, TypeError, ValueError):
                raise ValidationError({'document': 'Products, quantities, prices and total must match the approved order.'})
            for cell in ('C8', 'C9'):
                if sheet[cell].data_type == 'f':
                    raise ValidationError({'document': 'Formulas are not allowed in delivery fields.'})
            terms_cell = sheet.cell(total_row + 3, 1)
            if terms_cell.data_type == 'f':
                raise ValidationError({'document': 'Formulas are not allowed in terms.'})
            order.delivery_address = str(sheet['C8'].value or '').strip()
            order.terms = str(terms_cell.value or '').strip()
            updated_lines = [dict(line, details=str(sheet.cell(index, 3).value or '').strip()) for index, line in enumerate(order.lines, 13)]
            if not order.delivery_address or not order.terms:
                raise ValidationError({'document': 'Delivery address and terms are required.'})
            from django.utils.dateparse import parse_date
            delivery = str(sheet['C9'].value or '').strip()
            order.expected_delivery_date = parse_date(delivery) if delivery else None
            if delivery and not order.expected_delivery_date:
                raise ValidationError({'document': 'Use YYYY-MM-DD for the delivery date.'})
            cleaned = BytesIO()
            workbook.save(cleaned)
            order.uploaded_document = cleaned.getvalue()
            order.lines = updated_lines
            order.save(update_fields=['uploaded_document', 'delivery_address', 'terms', 'expected_delivery_date', 'lines'])
            record_audit(action=AuditLog.Action.UPDATE, module='requisitions', request=request, instance=order, details='Completed order template uploaded.')
        return Response(PurchaseOrderSerializer(order).data)


class CanTakePartInSigning(BasePermission):
    """Only procurement and the CFO take part in signing. Checked for every
    request method before the order is looked up, so no one else learns
    which orders exist."""

    message = "Only procurement and CFO accounts can sign purchase orders."

    def has_permission(self, request, view):
        return CanAccessProcurement().has_permission(request, view) or cfo(request.user)


class PurchaseOrderSigningView(APIView):
    permission_classes = [IsAuthenticated, CanTakePartInSigning]

    @transaction.atomic
    def post(self, request, pk):
        order = get_object_or_404(PurchaseOrder.objects.select_for_update(), pk=pk)
        action = request.data.get('action')
        procurement = CanAccessProcurement().has_permission(request, self)
        if action == 'request_cfo':
            if not procurement:
                raise PermissionDenied()
            if order.signing_state != 'UNSIGNED' or order.delivery_status == 'SENT':
                raise ValidationError('This order cannot be sent for signing.')
            if not get_user_model().objects.filter(is_active=True, groups__name__iregex=r'^(cfo|chief financial officer)$').exists():
                raise ValidationError('No active CFO account is available to sign this order.')
            if order.award_id:
                from .orders import purchase_order_copy_recipients

                recipient_ids = list(
                    get_user_model().objects.filter(
                        is_active=True,
                        groups__name__iregex=r'^(store manager|finance|finance officer)$',
                    ).exclude(email='').values_list('pk', flat=True).distinct()
                )
                # Award-backed orders are dispatched automatically after the CFO signs.
                # Validate and save the Store and Finance copies before sending the PO
                # into the CFO queue, so a signed order is always dispatchable.
                purchase_order_copy_recipients(recipient_ids)
                order.distribution_recipient_ids = recipient_ids
            order.signing_state = 'PENDING_CFO'
            update_fields = ['signing_state']
            if order.award_id:
                update_fields.append('distribution_recipient_ids')
            order.save(update_fields=update_fields)
            notify_roles(r'^(cfo|chief financial officer)$', 'Purchase order requires your signature', f'{order.reference} is awaiting your signature.', order)
        elif action == 'sign':
            if order.award_id and procurement and order.signing_state == 'UNSIGNED':
                raise ValidationError('Award-backed purchase orders must be sent to the CFO before signing.')
            if not ((procurement and order.signing_state == 'UNSIGNED') or (cfo(request.user) and order.signing_state == 'PENDING_CFO')):
                raise PermissionDenied('This order is not awaiting your signature.')
            signature = StaffSignature.objects.filter(user=request.user).first()
            if not signature:
                raise ValidationError({'signature': 'Set up your signature before signing.'})
            workbook = load_workbook(BytesIO(bytes(order.uploaded_document or purchase_order_workbook(order))))
            sheet = workbook['Purchase order']
            image = WorkbookImage(BytesIO(bytes(signature.image)))
            image.width, image.height = 140, 45
            sheet.add_image(image, f'B{18 + len(order.lines)}')
            signer = sheet.cell(21 + len(order.lines), 1)
            signer.value = f'Signed by: {request.user.get_full_name() or request.user.get_username()}'
            signer.data_type = 's'
            sheet.cell(21 + len(order.lines), 5, timezone.localtime().strftime('%d %b %Y %H:%M'))
            output = BytesIO()
            workbook.save(output)
            order.signed_document = output.getvalue()
            order.signing_state = 'SIGNED'
            order.signed_by = request.user
            order.signed_at = timezone.now()
            order.save(update_fields=['signed_document', 'signing_state', 'signed_by', 'signed_at'])
            if order.award_id and cfo(request.user):
                from .orders import dispatch_purchase_order

                dispatch_purchase_order(
                    order, request, order.distribution_recipient_ids, cfo_signed=True,
                )
            else:
                notify_user(order.generated_by, title='Purchase order signed', message=f'{order.reference} has been signed and is ready for distribution.', related=order)
            notify_roles(r'^(cfo|chief financial officer)$', 'Purchase order signed', f'{order.reference} has been signed.', order)
        else:
            raise ValidationError({'action': 'Choose request_cfo or sign.'})
        record_audit(action=AuditLog.Action.UPDATE, module='requisitions', request=request, instance=order, details=f'Purchase-order signing action: {action}.')
        return Response(PurchaseOrderSerializer(order).data)
