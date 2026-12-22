import json
import logging
import secrets
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from urllib.parse import urlencode

from PIL import Image, ImageOps, UnidentifiedImageError
from pillow_heif import register_heif_opener

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q, Sum
from django.http import HttpResponse, HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.text import get_valid_filename
from django.views import View
from django.views.decorators.csrf import csrf_exempt

from .banking import (
    MonzoAPIError,
    auto_match_transaction,
    delete_monzo_webhook,
    exchange_authorization_code,
    expense_reference,
    fetch_monzo_transaction,
    import_bank_csv,
    import_monzo_transaction,
    list_monzo_accounts,
    logout_monzo,
    match_payment,
    allocate_payment,
    undo_payment,
    monzo_configured,
    register_monzo_webhook,
    sync_monzo_transactions,
    is_fuel_transaction,
)
from .forms import (
    BankCSVImportForm,
    BankExpenseReviewForm,
    MonzoAccountForm,
    PaymentMatchForm,
    SplitPaymentForm,
)
from .models import (
    BankConnection,
    BankTransaction,
    BusinessBranch,
    Expense,
    ExpenseImportRule,
    PaymentMatch,
)
from .views import OfficeAccessMixin, OwnerOnlyMixin


logger = logging.getLogger(__name__)

MAX_RECEIPT_BYTES = 8 * 1024 * 1024
MAX_RECEIPT_PIXELS = 40_000_000
MAX_RECEIPT_DIMENSION = 2000

register_heif_opener(thumbnails=False)


def receipt_content_type(content):
    """Detect supported receipt formats from their file signatures."""

    if content.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if content.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if len(content) >= 12 and content[:4] == b'RIFF' and content[8:12] == b'WEBP':
        return 'image/webp'
    if (
        len(content) >= 12
        and content[4:8] == b'ftyp'
        and content[8:12] in {b'heic', b'heix', b'hevc', b'hevx', b'mif1'}
    ):
        return 'image/heic'
    return ''


def normalise_receipt_image(content):
    """Return a browser-safe, rotated and size-limited JPEG receipt."""

    try:
        with Image.open(BytesIO(content)) as source:
            if source.width * source.height > MAX_RECEIPT_PIXELS:
                raise ValueError('Receipt image dimensions are too large.')
            image = ImageOps.exif_transpose(source)
            image.thumbnail(
                (MAX_RECEIPT_DIMENSION, MAX_RECEIPT_DIMENSION),
                Image.Resampling.LANCZOS,
            )
            if image.mode in {'RGBA', 'LA'} or (
                image.mode == 'P' and 'transparency' in image.info
            ):
                rgba = image.convert('RGBA')
                background = Image.new('RGB', rgba.size, 'white')
                background.paste(rgba, mask=rgba.getchannel('A'))
                image = background
            else:
                image = image.convert('RGB')
            output = BytesIO()
            image.save(output, format='JPEG', quality=84, optimize=True)
            return output.getvalue()
    except (UnidentifiedImageError, OSError) as error:
        raise ValueError('Receipt image could not be read.') from error


def expense_inbox_redirect(status):
    if status not in {'review', 'recorded', 'excluded'}:
        status = 'review'
    return redirect(f'{reverse("office:expense-inbox")}?status={status}')


class PaymentsView(OfficeAccessMixin, View):
    template_name = 'office/payments.html'

    def get(self, request):
        connection = BankConnection.objects.filter(provider='monzo').first()
        transactions = BankTransaction.objects.filter(
            amount_minor__gt=0, currency='GBP'
        ).select_related('ignored_by').prefetch_related('allocations__invoice')
        status = request.GET.get('status', 'review')
        if status == 'matched':
            transactions = transactions.filter(allocations__isnull=False).distinct()
        elif status == 'ignored':
            transactions = transactions.filter(ignored_at__isnull=False)
        elif status == 'all':
            pass
        else:
            status = 'review'
            transactions = transactions.filter(
                allocations__isnull=True, ignored_at__isnull=True
            )
        base = BankTransaction.objects.filter(amount_minor__gt=0, currency='GBP')
        context = {
            'connection': connection,
            'connection_pending': bool(
                connection
                and not connection.active
                and connection.access_token_encrypted
            ),
            'monzo_configured': monzo_configured(),
            'callback_url': settings.MONZO_REDIRECT_URI,
            'transactions': transactions[:150],
            'status_filter': status,
            'review_count': base.filter(
                allocations__isnull=True, ignored_at__isnull=True
            ).count(),
            'matched_count': base.filter(allocations__isnull=False).distinct().count(),
            'ignored_count': base.filter(ignored_at__isnull=False).count(),
            'csv_form': BankCSVImportForm(),
        }
        return render(request, self.template_name, context)


class ExpenseInboxView(OfficeAccessMixin, View):
    template_name = 'office/expense_inbox.html'

    def get(self, request):
        outgoing = list(
            BankTransaction.objects.filter(
                amount_minor__lt=0,
                currency='GBP',
                settled_at__isnull=False,
            )
            .defer('receipt_image')
            .select_related('expense_record', 'ignored_by')[:500]
        )
        status = request.GET.get('status', 'review')
        if status not in {'review', 'recorded', 'excluded'}:
            status = 'review'

        def transaction_state(bank_transaction):
            if hasattr(bank_transaction, 'expense_record'):
                return 'recorded'
            if bank_transaction.ignored_at:
                return 'excluded'
            return 'review'

        for bank_transaction in outgoing:
            bank_transaction.expense_state = transaction_state(bank_transaction)
            bank_transaction.fuel_excluded = False
        review_count = sum(
            transaction.expense_state == 'review' for transaction in outgoing
        )
        excluded_count = sum(
            transaction.expense_state == 'excluded' for transaction in outgoing
        )
        transactions = [
            transaction
            for transaction in outgoing
            if transaction.expense_state == status
        ] if status != 'recorded' else []

        expenses = Expense.objects.select_related(
            'employee',
            'property',
            'property__customer',
            'bank_transaction',
        )
        selected_branch = request.session.get('office_branch')
        if selected_branch in BusinessBranch.values:
            expenses = expenses.filter(
                Q(branch=selected_branch) | Q(branch=Expense.Branch.SHARED)
            )

        recorded_count = expenses.filter(voided_at__isnull=True).count()
        expense_status = request.GET.get('expense_status', 'active')
        if expense_status == 'void':
            expenses = expenses.filter(voided_at__isnull=False)
        elif expense_status == 'all':
            pass
        else:
            expense_status = 'active'
            expenses = expenses.filter(voided_at__isnull=True)
        category = request.GET.get('category', '')
        if category in Expense.Category.values:
            expenses = expenses.filter(category=category)
        else:
            category = ''
        expense_total = expenses.aggregate(total=Sum('amount'))['total'] or 0
        return render(
            request,
            self.template_name,
            {
                'transactions': transactions,
                'expenses': expenses[:500] if status == 'recorded' else [],
                'status_filter': status,
                'review_count': review_count,
                'recorded_count': recorded_count,
                'excluded_count': excluded_count,
                'expense_status': expense_status,
                'selected_category': category,
                'expense_categories': Expense.Category.choices,
                'expense_total': expense_total,
            },
        )


class BankExpenseReviewView(OfficeAccessMixin, View):
    template_name = 'office/expense_bank_review.html'

    def get_transaction(self, pk):
        return get_object_or_404(
            BankTransaction.objects.select_related('expense_record'),
            pk=pk,
            amount_minor__lt=0,
            currency='GBP',
            settled_at__isnull=False,
        )

    def get(self, request, pk):
        bank_transaction = self.get_transaction(pk)
        if hasattr(bank_transaction, 'expense_record'):
            messages.info(request, 'This payment is already recorded as an expense.')
            return redirect('office:expense-inbox')
        if bank_transaction.ignored_at:
            messages.warning(request, 'This payment is excluded from expenses.')
            return redirect('office:expense-inbox')
        return render(
            request,
            self.template_name,
            {
                'bank_transaction': bank_transaction,
                'form': BankExpenseReviewForm(
                    bank_transaction=bank_transaction
                ),
            },
        )

    def post(self, request, pk):
        with transaction.atomic():
            bank_transaction = get_object_or_404(
                BankTransaction.objects.select_for_update(),
                pk=pk,
                amount_minor__lt=0,
                currency='GBP',
                settled_at__isnull=False,
            )
            if hasattr(bank_transaction, 'expense_record'):
                messages.info(
                    request, 'This payment is already recorded as an expense.'
                )
                return redirect('office:expense-inbox')
            form = BankExpenseReviewForm(
                request.POST, bank_transaction=bank_transaction
            )
            if form.is_valid():
                expense = Expense(
                    branch=form.cleaned_data['branch'],
                    expense_date=(
                        bank_transaction.settled_at
                        or bank_transaction.transaction_at
                    ).date(),
                    supplier=form.cleaned_data['supplier'],
                    category=form.cleaned_data['category'],
                    employee=form.cleaned_data['employee'],
                    description=form.cleaned_data['description'],
                    amount=abs(bank_transaction.amount),
                    business_percentage=100,
                    payment_method=Expense.PaymentMethod.BANK,
                    reference=expense_reference(bank_transaction),
                    bank_transaction=bank_transaction,
                    created_by=request.user,
                    updated_by=request.user,
                )
                expense.full_clean()
                expense.save()
                if form.cleaned_data['remember_supplier']:
                    match_text = (
                        bank_transaction.description
                        or bank_transaction.reference
                    ).strip()[:160]
                    if match_text:
                        rule, created = ExpenseImportRule.objects.get_or_create(
                            match_text=match_text,
                            defaults={
                                'branch': expense.branch,
                                'supplier': expense.supplier,
                                'category': expense.category,
                                'employee': expense.employee,
                                'description': expense.description,
                                'created_by': request.user,
                                'updated_by': request.user,
                            },
                        )
                        if not created:
                            rule.branch = expense.branch
                            rule.supplier = expense.supplier
                            rule.category = expense.category
                            rule.employee = expense.employee
                            rule.description = expense.description
                            rule.active = True
                            rule.updated_by = request.user
                            rule.save()
                messages.success(
                    request,
                    'Expense recorded from Monzo without changing the bank transaction.',
                )
                return expense_inbox_redirect('recorded')
        return render(
            request,
            self.template_name,
            {'bank_transaction': bank_transaction, 'form': form},
        )


class BankExpenseReceiptUploadView(OfficeAccessMixin, View):
    def post(self, request, pk):
        bank_transaction = get_object_or_404(
            BankTransaction,
            pk=pk,
            amount_minor__lt=0,
            currency='GBP',
            settled_at__isnull=False,
        )
        uploaded = request.FILES.get('receipt')
        if not uploaded:
            messages.error(request, 'Choose or photograph a receipt first.')
            return expense_inbox_redirect(request.POST.get('status'))
        if uploaded.size > MAX_RECEIPT_BYTES:
            messages.error(request, 'Receipt images must be no larger than 8 MB.')
            return expense_inbox_redirect(request.POST.get('status'))
        content = uploaded.read()
        detected_type = receipt_content_type(content)
        if not detected_type:
            messages.error(
                request,
                'Use a JPEG, PNG, WebP or HEIC receipt image.',
            )
            return expense_inbox_redirect(request.POST.get('status'))
        try:
            content = normalise_receipt_image(content)
        except ValueError as error:
            messages.error(request, str(error))
            return expense_inbox_redirect(request.POST.get('status'))
        original_name = Path(uploaded.name).name
        filename = f'{Path(original_name).stem or "receipt"}.jpg'
        bank_transaction.receipt_image = content
        bank_transaction.receipt_content_type = 'image/jpeg'
        bank_transaction.receipt_filename = get_valid_filename(filename)[:180]
        bank_transaction.receipt_uploaded_at = timezone.now()
        bank_transaction.receipt_uploaded_by = request.user
        bank_transaction.save(
            update_fields=[
                'receipt_image',
                'receipt_content_type',
                'receipt_filename',
                'receipt_uploaded_at',
                'receipt_uploaded_by',
                'updated_at',
            ]
        )
        messages.success(request, 'Receipt saved to this bank transaction.')
        return expense_inbox_redirect(request.POST.get('status'))


class BankExpenseReceiptView(OfficeAccessMixin, View):
    def get(self, request, pk):
        bank_transaction = get_object_or_404(
            BankTransaction,
            pk=pk,
            amount_minor__lt=0,
            currency='GBP',
            receipt_image__isnull=False,
        )
        content = bytes(bank_transaction.receipt_image)
        content_type = bank_transaction.receipt_content_type
        if content_type != 'image/jpeg':
            try:
                content = normalise_receipt_image(content)
                content_type = 'image/jpeg'
            except ValueError:
                pass
        response = HttpResponse(
            content,
            content_type=content_type,
        )
        filename = bank_transaction.receipt_filename or f'receipt-{pk}'
        safe_filename = filename.replace('"', '')
        response['Content-Disposition'] = f'inline; filename="{safe_filename}"'
        response['X-Content-Type-Options'] = 'nosniff'
        response['Cache-Control'] = 'private, no-store'
        return response


class BankExpenseIgnoreView(OfficeAccessMixin, View):
    def post(self, request, pk):
        bank_transaction = get_object_or_404(
            BankTransaction,
            pk=pk,
            amount_minor__lt=0,
            currency='GBP',
            settled_at__isnull=False,
        )
        if not hasattr(bank_transaction, 'expense_record'):
            bank_transaction.ignored_at = timezone.now()
            bank_transaction.ignored_by = request.user
            bank_transaction.save(
                update_fields=['ignored_at', 'ignored_by', 'updated_at']
            )
            messages.success(request, 'Payment excluded from business expenses.')
        return redirect('office:expense-inbox')


class BankExpenseRestoreView(OfficeAccessMixin, View):
    def post(self, request, pk):
        bank_transaction = get_object_or_404(
            BankTransaction,
            pk=pk,
            amount_minor__lt=0,
            currency='GBP',
            settled_at__isnull=False,
        )
        if not hasattr(bank_transaction, 'expense_record'):
            bank_transaction.ignored_at = None
            bank_transaction.ignored_by = None
            bank_transaction.save(
                update_fields=['ignored_at', 'ignored_by', 'updated_at']
            )
            messages.success(request, 'Payment returned to expense review.')
        return redirect('office:expense-inbox')


class MonzoConnectView(OwnerOnlyMixin, View):
    def post(self, request):
        if not monzo_configured():
            messages.error(
                request,
                'Add the Monzo client ID, secret and callback URL before connecting.',
            )
            return redirect('office:payments')
        state = secrets.token_urlsafe(32)
        request.session['monzo_oauth_state'] = state
        query = urlencode(
            {
                'client_id': settings.MONZO_CLIENT_ID,
                'redirect_uri': settings.MONZO_REDIRECT_URI,
                'response_type': 'code',
                'state': state,
            }
        )
        return HttpResponseRedirect(f'{settings.MONZO_AUTHORIZE_URL}?{query}')


class MonzoCallbackView(OwnerOnlyMixin, View):
    def get(self, request):
        expected_state = request.session.pop('monzo_oauth_state', '')
        if not expected_state or not secrets.compare_digest(
            request.GET.get('state', ''), expected_state
        ):
            messages.error(request, 'The Monzo connection could not be verified.')
            return redirect('office:payments')
        code = request.GET.get('code', '')
        if not code:
            messages.error(request, 'Monzo did not return an authorisation code.')
            return redirect('office:payments')
        try:
            payload = exchange_authorization_code(code)
        except MonzoAPIError as error:
            messages.error(request, str(error))
            return redirect('office:payments')
        connection, _ = BankConnection.objects.get_or_create(
            provider='monzo', defaults={'connected_by': request.user}
        )
        connection.connected_by = request.user
        connection.account_id = ''
        connection.account_name = ''
        connection.active = False
        connection.webhook_id = ''
        connection.set_tokens(
            payload['access_token'], payload.get('refresh_token', '')
        )
        connection.token_expires_at = timezone.now() + timedelta(
            seconds=payload.get('expires_in', 21600)
        )
        connection.save()
        messages.info(
            request,
            'Email confirmed. Approve Avonmoor Office in the Monzo app, '
            'then select Continue setup.',
        )
        return redirect('office:payments')


class MonzoAccountView(OwnerOnlyMixin, View):
    template_name = 'office/monzo_account.html'

    def get_connection(self):
        return get_object_or_404(BankConnection, provider='monzo')

    def accounts(self, request, connection):
        try:
            return list_monzo_accounts(connection)
        except MonzoAPIError as error:
            if error.status_code in {401, 403}:
                messages.warning(
                    request,
                    'Monzo approval is still required. Open the Monzo app, '
                    'approve Avonmoor Office, then select Continue setup.',
                )
            else:
                messages.error(request, str(error))
            return None

    def get(self, request):
        connection = self.get_connection()
        accounts = self.accounts(request, connection)
        if accounts is None:
            return redirect('office:payments')
        return render(
            request,
            self.template_name,
            {'form': MonzoAccountForm(accounts=accounts)},
        )

    def post(self, request):
        connection = self.get_connection()
        accounts = self.accounts(request, connection)
        if accounts is None:
            return redirect('office:payments')
        form = MonzoAccountForm(request.POST, accounts=accounts)
        if not form.is_valid():
            return render(request, self.template_name, {'form': form})
        account = form.selected_account()
        connection.account_id = account['id']
        connection.account_name = account.get('description') or account['id']
        connection.active = True
        connection.save(
            update_fields=['account_id', 'account_name', 'active', 'updated_at']
        )
        webhook_url = request.build_absolute_uri(
            reverse('office:monzo-webhook')
        )
        try:
            connection.webhook_id = register_monzo_webhook(
                connection, webhook_url
            )
            connection.save(update_fields=['webhook_id', 'updated_at'])
        except MonzoAPIError:
            logger.exception('Monzo webhook registration failed')
            messages.warning(
                request,
                'The account connected, but live updates could not be enabled. '
                'Use Sync now while this is corrected.',
            )
        try:
            imported, matched = sync_monzo_transactions(connection)
        except (MonzoAPIError, ValidationError):
            logger.exception('Initial Monzo sync failed')
            messages.warning(
                request,
                'The account connected, but the first transaction sync failed.',
            )
        else:
            messages.success(
                request,
                f'Monzo connected. Imported {imported} new transaction(s); '
                f'{matched} matched automatically.',
            )
        return redirect('office:payments')


class MonzoSyncView(OfficeAccessMixin, View):
    def post(self, request):
        connection = BankConnection.objects.filter(provider='monzo', active=True).first()
        if connection is None:
            messages.warning(request, 'Connect Monzo before syncing transactions.')
            return redirect('office:payments')
        try:
            imported, matched = sync_monzo_transactions(connection)
        except (MonzoAPIError, ValidationError) as error:
            logger.exception('Monzo sync failed')
            messages.error(request, f'Monzo sync failed: {error}')
        else:
            messages.success(
                request,
                f'Sync complete: {imported} new transaction(s), '
                f'{matched} matched automatically.',
            )
        return redirect('office:expense-inbox' if request.POST.get('return_to') == 'expenses' else 'office:payments')


class MonzoDisconnectView(OwnerOnlyMixin, View):
    def post(self, request):
        connection = get_object_or_404(BankConnection, provider='monzo')
        try:
            delete_monzo_webhook(connection)
            logout_monzo(connection)
        except MonzoAPIError:
            logger.exception('Monzo remote disconnect was incomplete')
        connection.active = False
        connection.webhook_id = ''
        connection.access_token_encrypted = ''
        connection.refresh_token_encrypted = ''
        connection.token_expires_at = None
        connection.save(
            update_fields=[
                'active',
                'webhook_id',
                'access_token_encrypted',
                'refresh_token_encrypted',
                'token_expires_at',
                'updated_at',
            ]
        )
        messages.success(
            request,
            'Monzo disconnected. Imported payment history has been retained.',
        )
        return redirect('office:payments')


class BankCSVImportView(OfficeAccessMixin, View):
    def post(self, request):
        form = BankCSVImportForm(request.POST, request.FILES)
        if not form.is_valid():
            messages.error(request, '; '.join(form.errors['csv_file']))
            return redirect('office:payments')
        try:
            imported, duplicates, matched = import_bank_csv(
                form.cleaned_data['csv_file']
            )
        except ValidationError as error:
            messages.error(request, '; '.join(error.messages))
        else:
            messages.success(
                request,
                f'CSV import complete: {imported} new transaction(s), '
                f'{duplicates} duplicate(s), {matched} matched automatically.',
            )
        return redirect('office:payments')


class PaymentMatchView(OfficeAccessMixin, View):
    template_name = 'office/payment_match.html'

    def get_transaction(self, pk):
        return get_object_or_404(
            BankTransaction, pk=pk
        )

    def get(self, request, pk):
        bank_transaction = self.get_transaction(pk)
        if bank_transaction.allocations.exists():
            messages.warning(request, 'This payment is already matched.')
            return redirect('office:payments')
        return render(
            request,
            self.template_name,
            {
                'bank_transaction': bank_transaction,
                'form': PaymentMatchForm(bank_transaction=bank_transaction),
            },
        )

    def post(self, request, pk):
        bank_transaction = self.get_transaction(pk)
        form = PaymentMatchForm(
            request.POST, bank_transaction=bank_transaction
        )
        if form.is_valid():
            try:
                match_payment(
                    bank_transaction,
                    form.cleaned_data['invoice'],
                    method=PaymentMatch.Method.MANUAL,
                    user=request.user,
                )
            except ValidationError as error:
                form.add_error(None, '; '.join(error.messages))
            else:
                messages.success(request, 'Payment matched and invoice balance updated.')
                return redirect('office:payments')
        return render(
            request,
            self.template_name,
            {'bank_transaction': bank_transaction, 'form': form},
        )


class SplitPaymentView(OfficeAccessMixin, View):
    def get(self, request, pk):
        receipt = get_object_or_404(BankTransaction, pk=pk)
        if receipt.review_status != 'review' or not receipt.is_incoming:
            messages.warning(request, 'Select an incoming payment still in Review.')
            return redirect('office:payments')
        form = SplitPaymentForm(
            request.POST if request.method == 'POST' else None, bank_transaction=receipt,
        )
        if form.is_valid():
            try:
                matches = allocate_payment(
                    receipt, form.cleaned_data['amounts'], user=request.user,
                    method=PaymentMatch.Method.MANUAL, note=form.cleaned_data['note'],
                )
            except ValidationError as error:
                form.add_error(None, error)
            else:
                numbers = ', '.join(m.invoice.number for m in matches)
                messages.success(request, f'£{receipt.amount:.2f} allocated to {numbers}.')
                return redirect('office:payments')
        return render(request, 'office/payment_split.html', {
            'bank_transaction': receipt, 'form': form,
        })

    post = get


class PaymentIgnoreView(OfficeAccessMixin, View):
    @transaction.atomic
    def post(self, request, pk):
        bank_transaction = get_object_or_404(BankTransaction.objects.select_for_update(), pk=pk)
        if not bank_transaction.allocations.exists():
            bank_transaction.ignored_at = timezone.now()
            bank_transaction.ignored_by = request.user
            bank_transaction.save(
                update_fields=['ignored_at', 'ignored_by', 'updated_at']
            )
            messages.success(request, 'Payment marked as not Avonmoor.')
        return redirect('office:payments')


class PaymentRestoreView(OfficeAccessMixin, View):
    def post(self, request, pk):
        bank_transaction = get_object_or_404(BankTransaction, pk=pk)
        bank_transaction.ignored_at = None
        bank_transaction.ignored_by = None
        bank_transaction.save(
            update_fields=['ignored_at', 'ignored_by', 'updated_at']
        )
        auto_match_transaction(bank_transaction)
        messages.success(request, 'Payment returned to the review queue.')
        return redirect('office:payments')


class PaymentUnmatchView(OfficeAccessMixin, View):
    def post(self, request, pk):
        payment_match = get_object_or_404(
            PaymentMatch.objects.select_related('invoice'), pk=pk
        )
        try:
            undo_payment(payment_match)
        except ValidationError as error:
            messages.warning(request, error.messages[0])
        else:
            messages.success(request, 'Payment returned to Review and invoice balances updated.')
        return redirect('office:payments')


@method_decorator(csrf_exempt, name='dispatch')
class MonzoWebhookView(View):
    http_method_names = ['post']

    def post(self, request):
        if len(request.body) > 256 * 1024:
            return HttpResponse(status=413)
        try:
            event = json.loads(request.body.decode('utf-8'))
            data = event.get('data') or {}
            transaction_id = data.get('id')
            account_id = data.get('account_id')
        except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
            return HttpResponse(status=400)
        if event.get('type') != 'transaction.created' or not transaction_id:
            return HttpResponse(status=202)
        connection = BankConnection.objects.filter(
            provider='monzo', active=True, account_id=account_id
        ).first()
        if not connection:
            return HttpResponse(status=202)
        try:
            verified = fetch_monzo_transaction(connection, transaction_id)
            if (
                verified.get('account_id') != connection.account_id
                or int(verified.get('amount', 0)) == 0
                or (verified.get('currency') or 'GBP').upper() != 'GBP'
            ):
                return HttpResponse(status=202)
            bank_transaction, _ = import_monzo_transaction(
                verified, connection.account_id
            )
            auto_match_transaction(bank_transaction)
        except (MonzoAPIError, ValidationError, ValueError, TypeError):
            logger.exception('Verified Monzo webhook processing failed')
        return HttpResponse(status=202)
