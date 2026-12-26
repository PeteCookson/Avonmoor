import json
import math
import re
from decimal import Decimal
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from django.conf import settings
from django.contrib import messages
from django.core.cache import cache
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views import View

from avonmoor.email_notifications import send_branded_notification
from avonmoor.public_analytics import queue_event, take_event

from .forms import PropertyForm, RoofEstimateForm, SurveyRequestForm
from .models import CustomerSurveyLead
from .services import RainfallUnavailable, build_public_estimate
from water_survey.services.rainfall import find_nearest_rainfall_point


PROPERTY_SESSION_KEY = 'water_calculator_property'
ESTIMATE_SESSION_KEY = 'water_calculator_estimate'
REPORT_UNLOCKED_SESSION_KEY = 'water_calculator_report_unlocked'
LEAD_REFERENCE_SESSION_KEY = 'water_calculator_lead_reference'
POSTCODE_PATTERN = re.compile(r'^[A-Z]{1,2}\d[A-Z\d]?\d[A-Z]{2}$')


def format_storage_range(lead):
    if lead.indicative_storage_high_litres is None:
        return f'{lead.indicative_storage_low_litres:,} litres'
    return (
        f'{lead.indicative_storage_low_litres:,}–'
        f'{lead.indicative_storage_high_litres:,} litres'
    )


class PostcodeLocationView(View):
    def get(self, request):
        postcode = ''.join(request.GET.get('postcode', '').upper().split())
        property_data = request.session.get(PROPERTY_SESSION_KEY) or {}
        session_postcode = ''.join(
            property_data.get('postcode', '').upper().split()
        )
        if (
            not POSTCODE_PATTERN.fullmatch(postcode)
            or postcode != session_postcode
        ):
            return JsonResponse({'error': 'Invalid postcode.'}, status=400)

        cache_key = f'water-calculator-postcode:{postcode}'
        cached_location = cache.get(cache_key)
        if cached_location:
            return JsonResponse(cached_location)

        api_url = f'https://api.postcodes.io/postcodes/{quote(postcode)}'
        api_request = Request(
            api_url,
            headers={
                'Accept': 'application/json',
                'User-Agent': 'Avonmoor-Rainwater-Calculator/1.0',
            },
        )
        try:
            with urlopen(api_request, timeout=5) as response:
                payload = json.loads(response.read().decode('utf-8'))
            result = payload['result']
            location = {
                'latitude': float(result['latitude']),
                'longitude': float(result['longitude']),
            }
        except (
            HTTPError,
            URLError,
            TimeoutError,
            json.JSONDecodeError,
            KeyError,
            TypeError,
            ValueError,
        ):
            return JsonResponse(
                {'error': 'Postcode lookup is currently unavailable.'},
                status=502,
            )

        cache.set(cache_key, location, timeout=86400)
        return JsonResponse(location)


class RainfallCoverageView(View):
    """Use the same cached grid match as the public yield calculation."""
    def get(self, request):
        if not request.session.get(PROPERTY_SESSION_KEY):
            return JsonResponse({'error': 'Start with the property address.'}, status=400)
        try:
            latitude = float(request.GET.get('latitude', ''))
            longitude = float(request.GET.get('longitude', ''))
            if not (math.isfinite(latitude) and math.isfinite(longitude)
                    and -90 <= latitude <= 90 and -180 <= longitude <= 180):
                raise ValueError
        except (TypeError, ValueError):
            return JsonResponse({'error': 'Invalid coordinates.'}, status=400)
        point, _distance = find_nearest_rainfall_point(latitude, longitude)
        return JsonResponse({'covered': point is not None})


class PropertyStepView(View):
    template_name = 'water_calculator/property_step.html'

    def get(self, request):
        form = PropertyForm(initial=request.session.get(PROPERTY_SESSION_KEY))
        return render(request, self.template_name, {'form': form})

    def post(self, request):
        form = PropertyForm(request.POST)
        if form.is_valid():
            request.session.set_expiry(3600)
            request.session[PROPERTY_SESSION_KEY] = form.cleaned_data
            request.session.pop(ESTIMATE_SESSION_KEY, None)
            request.session.pop(REPORT_UNLOCKED_SESSION_KEY, None)
            request.session.pop(LEAD_REFERENCE_SESSION_KEY, None)
            return redirect('water_calculator:measure')
        return render(request, self.template_name, {'form': form})


class RoofMeasureStepView(View):
    template_name = 'water_calculator/roof_step.html'

    def dispatch(self, request, *args, **kwargs):
        self.property_data = request.session.get(PROPERTY_SESSION_KEY)
        if not self.property_data:
            return redirect('water_calculator:start')
        return super().dispatch(request, *args, **kwargs)

    def get_context(self, form, outside_grid=False):
        address = ', '.join(
            part
            for part in (
                self.property_data.get('address_line_1'),
                self.property_data.get('town'),
                self.property_data.get('postcode'),
                'UK',
            )
            if part
        )
        return {
            'form': form,
            'property': self.property_data,
            'map_address': address,
            'google_maps_api_key': settings.GOOGLE_MAPS_API_KEY,
            'outside_grid': outside_grid,
        }

    def get(self, request):
        return render(
            request,
            self.template_name,
            self.get_context(RoofEstimateForm()),
        )

    def post(self, request):
        form = RoofEstimateForm(request.POST)
        outside_grid = False
        if form.is_valid():
            try:
                estimate = build_public_estimate(
                    self.property_data, form.cleaned_data
                )
            except RainfallUnavailable as error:
                form.add_error(None, str(error))
                outside_grid = True
            else:
                request.session[ESTIMATE_SESSION_KEY] = estimate
                request.session.pop(REPORT_UNLOCKED_SESSION_KEY, None)
                request.session.pop(LEAD_REFERENCE_SESSION_KEY, None)
                queue_event(request, 'avonmoor_calculator_complete')
                return redirect('water_calculator:results')
        return render(request, self.template_name, self.get_context(form, outside_grid))


class ResultsView(View):
    template_name = 'water_calculator/results.html'

    def get(self, request):
        estimate = request.session.get(ESTIMATE_SESSION_KEY)
        if not estimate:
            return redirect('water_calculator:start')
        lead = None
        lead_reference = request.session.get(LEAD_REFERENCE_SESSION_KEY)
        if lead_reference:
            lead = CustomerSurveyLead.objects.filter(
                reference=lead_reference
            ).first()
        return render(
            request,
            self.template_name,
            {
                'estimate': estimate,
                'analytics_event': take_event(request, 'calculator'),
                'lead_form': SurveyRequestForm(),
                'lead': lead,
                'full_report_unlocked': bool(lead) or request.session.get(
                    REPORT_UNLOCKED_SESSION_KEY, False
                ),
            },
        )


class SurveyRequestView(View):
    def post(self, request):
        estimate = request.session.get(ESTIMATE_SESSION_KEY)
        if not estimate:
            return redirect('water_calculator:start')

        lead_reference = request.session.get(LEAD_REFERENCE_SESSION_KEY)
        if lead_reference and CustomerSurveyLead.objects.filter(
            reference=lead_reference
        ).exists():
            request.session[REPORT_UNLOCKED_SESSION_KEY] = True
            return redirect(reverse('water_calculator:results'))

        form = SurveyRequestForm(request.POST)
        if not form.is_valid():
            return render(
                request,
                'water_calculator/results.html',
                {
                    'estimate': estimate,
                    'lead_form': form,
                    'full_report_unlocked': False,
                },
            )

        lead = form.save(commit=False)
        lead.address_line_1 = estimate['address_line_1']
        lead.town = estimate['town']
        lead.postcode = estimate['postcode']
        lead.latitude = Decimal(estimate['latitude'])
        lead.longitude = Decimal(estimate['longitude'])
        lead.roof_area_m2 = Decimal(estimate['roof_area_m2'])
        lead.roof_polygon = estimate['roof_polygon']
        lead.roof_material = estimate['roof_material']
        lead.runoff_coefficient = Decimal(estimate['runoff_coefficient'])
        lead.system_efficiency = Decimal(estimate['system_efficiency'])
        lead.intended_use = estimate['intended_use']
        lead.has_existing_collection = estimate['has_existing_collection']
        lead.location_method = estimate.get('location_method', 'map')
        lead.annual_rainfall_mm = Decimal(estimate['annual_rainfall_mm'])
        lead.gross_rainfall_litres = Decimal(
            estimate['gross_rainfall_litres']
        )
        lead.estimated_annual_harvest_litres = Decimal(
            estimate['annual_harvest_litres']
        )
        if estimate['uncaptured_litres'] is not None:
            lead.uncaptured_litres = Decimal(estimate['uncaptured_litres'])
        lead.indicative_storage_low_litres = estimate['storage_low_litres']
        lead.indicative_storage_high_litres = estimate['storage_high_litres']
        lead.rainfall_source = estimate['rainfall_source']
        lead.rainfall_reference_period = estimate['rainfall_reference_period']
        lead.rainfall_distance_km = Decimal(estimate['rainfall_distance_km'])
        lead.monthly_estimate = estimate['monthly_rows']
        lead.consented_at = timezone.now()
        lead.save()

        send_branded_notification(
            subject=(
                f'RAINWATER LEAD — Detailed estimate accessed — '
                f'{lead.postcode} — {lead.name}'
            ),
            heading='Detailed Estimate Accessed',
            notification_type='rainwater',
            message=(
                'The customer unlocked the detailed calculator results. '
                'They have not yet requested a site survey.'
            ),
            message_label='Calculator Activity',
            fields=[
                ('Name', lead.name),
                ('Email', lead.email),
                ('Phone', lead.phone),
                (
                    'Property',
                    ', '.join(
                        part for part in (
                            lead.address_line_1,
                            lead.town,
                            lead.postcode,
                        ) if part
                    ),
                ),
                ('Location', lead.get_location_method_display()),
                ('Roof area', f'{lead.roof_area_m2} m²'),
                ('Roof material', lead.get_roof_material_display()),
                ('Intended use', lead.get_intended_use_display()),
                (
                    'Existing collection',
                    'Yes' if lead.has_existing_collection else 'No',
                ),
                (
                    'Estimated annual harvest',
                    f'{lead.estimated_annual_harvest_litres:,.0f} litres/year',
                ),
                (
                    'Indicative storage',
                    format_storage_range(lead),
                ),
                ('Reference', lead.reference),
            ],
            reply_to=lead.email,
            fail_silently=True,
        )
        request.session[LEAD_REFERENCE_SESSION_KEY] = str(lead.reference)
        request.session[REPORT_UNLOCKED_SESSION_KEY] = True
        queue_event(request, 'avonmoor_estimate_unlocked')
        messages.success(request, 'Your full rainwater estimate is now available.')
        return redirect(reverse('water_calculator:results'))


class SiteSurveyRequestView(View):
    def post(self, request):
        estimate = request.session.get(ESTIMATE_SESSION_KEY)
        lead_reference = request.session.get(LEAD_REFERENCE_SESSION_KEY)
        if not estimate or not lead_reference:
            return redirect('water_calculator:start')

        lead = CustomerSurveyLead.objects.filter(
            reference=lead_reference
        ).first()
        if lead is None:
            request.session.pop(LEAD_REFERENCE_SESSION_KEY, None)
            return redirect('water_calculator:start')

        if lead.survey_requested_at is None:
            lead.survey_requested_at = timezone.now()
            update_fields = ['survey_requested_at', 'updated_at']
            if lead.status == CustomerSurveyLead.Status.NEW:
                lead.status = CustomerSurveyLead.Status.SURVEY_REQUESTED
                update_fields.append('status')
            lead.save(update_fields=update_fields)
            queue_event(request, 'avonmoor_survey_requested')

            send_branded_notification(
                subject=(
                    f'RAINWATER SURVEY REQUESTED — {lead.postcode} — '
                    f'{lead.name}'
                ),
                heading='Site Survey Requested',
                notification_type='rainwater',
                message=(
                    'The customer has asked Avonmoor to contact them and '
                    'arrange the next step for a rainwater site survey.'
                ),
                message_label='Action Required',
                fields=[
                    ('Name', lead.name),
                    ('Email', lead.email),
                    ('Phone', lead.phone),
                    (
                        'Property',
                        ', '.join(
                            part for part in (
                                lead.address_line_1,
                                lead.town,
                                lead.postcode,
                            ) if part
                        ),
                    ),
                    ('Intended use', lead.get_intended_use_display()),
                    ('Roof area', f'{lead.roof_area_m2} m²'),
                    (
                        'Estimated annual harvest',
                        f'{lead.estimated_annual_harvest_litres:,.0f} '
                        'litres/year',
                    ),
                    (
                        'Indicative storage',
                        format_storage_range(lead),
                    ),
                    ('Reference', lead.reference),
                ],
                reply_to=lead.email,
                fail_silently=True,
            )

        messages.success(
            request,
            'Your site survey request has been received. We will contact you '
            'to discuss the property and arrange the next step.',
        )
        return redirect(reverse('water_calculator:results'))


class ThanksView(View):
    template_name = 'water_calculator/thanks.html'

    def get(self, request):
        reference = request.session.get(LEAD_REFERENCE_SESSION_KEY)
        if not reference:
            messages.info(request, 'Start a new estimate when you are ready.')
            return redirect('water_calculator:start')
        return render(request, self.template_name, {'reference': reference})
