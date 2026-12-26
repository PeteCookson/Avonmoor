import json
import re
from html import unescape
from unittest.mock import patch
from xml.etree import ElementTree

from django.core import mail
from django.contrib.staticfiles import finders
from django.test import TestCase

from .forms import ContactForm
from .models import Contact


class ContactPageTests(TestCase):
    def test_analytics_has_opt_in_controls_and_no_unconditional_tag(self):
        for path in ('/', '/garden-property-maintenance/', '/contact/', '/privacy/', '/rainwater-calculator/'):
            response = self.client.get(path)
            self.assertContains(response, 'Reject analytics')
            self.assertContains(response, 'Accept analytics')
            self.assertContains(response, 'Cookie settings')
            self.assertNotContains(response, 'googletagmanager.com/gtm.js')
        self.assertIsNotNone(finders.find('js/analytics-consent.js'))

    @patch('contact.views.send_branded_notification')
    def test_enquiry_event_is_consent_gated_and_one_time(self, notify):
        data = {'name': 'Test Customer', 'email': 'test@example.com',
                'phone_number': '', 'postcode': 'TQ10 9AB', 'subject': 'Garden',
                'message': 'Please quote for maintenance.'}
        self.client.post('/contact/', data)
        self.assertNotContains(self.client.get('/contact/?success=1'), 'data-event="avonmoor_garden_enquiry"')
        self.client.cookies['avonmoor_analytics_v1'] = 'allow'
        self.client.post('/contact/', data)
        self.assertContains(self.client.get('/contact/?success=1'), 'data-event="avonmoor_garden_enquiry"')
        self.assertNotContains(self.client.get('/contact/?success=1'), 'data-event="avonmoor_garden_enquiry"')
        invalid = dict(data, email='invalid')
        self.client.post('/contact/', invalid)
        self.assertNotContains(self.client.get('/contact/?success=1'), 'data-event="avonmoor_garden_enquiry"')

    def test_landline_and_spring_booking_banner(self):
        for path in ('/', '/garden-property-maintenance/', '/rainwater-harvesting/', '/emergency-water/', '/contact/'):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertContains(response, 'class="header-phone" href="tel:+441364223349">01364 223349</a>')
        garden = self.client.get('/garden-property-maintenance/')
        html = garden.content.decode()
        self.assertContains(garden, 'class="spring-booking-banner"')
        self.assertLess(html.index('class="spring-booking-banner"'), html.index('class="service-hero garden-hero"'))
        banner = html.split('class="spring-booking-banner"', 1)[1].split('</aside>', 1)[0]
        banner_text = unescape(re.sub(r'<[^>]+>', '', banner.split('<p>', 1)[1].split('</p>', 1)[0]))
        self.assertEqual(banner_text, 'Now booking spring garden tidy-ups & regular maintenance slots across South Brent, Buckfastleigh and Ivybridge. Call 01364 223349 or enquire online.')
        self.assertIn('href="tel:+441364223349"', banner)
        self.assertIn('href="/contact/?service=garden"', banner)
        for path in ('/', '/garden-property-maintenance/'):
            with self.subTest(marketing_page=path):
                body = self.client.get(path).content.decode().split('<body', 1)[1]
                for district in ('TQ10', 'TQ11', 'PL21'):
                    self.assertNotIn(district, body)
        self.assertContains(garden, 'South Brent (TQ10), Buckfastleigh (TQ11), and Ivybridge (PL21)')
        self.assertContains(self.client.get('/contact/'), '<p><a href="tel:+441364223349">01364 223349</a></p>', html=True)

    def test_public_sitemap_contains_only_public_entry_pages(self):
        response = self.client.get('/sitemap.xml')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/xml')
        root = ElementTree.fromstring(response.content)
        ns = {'s': 'http://www.sitemaps.org/schemas/sitemap/0.9'}
        locations = [loc.text for loc in root.findall('s:url/s:loc', ns)]
        self.assertEqual(locations, [
            'https://www.avonmoor.co.uk/',
            'https://www.avonmoor.co.uk/garden-property-maintenance/',
            'https://www.avonmoor.co.uk/rainwater-harvesting/',
            'https://www.avonmoor.co.uk/rainwater-calculator/',
            'https://www.avonmoor.co.uk/emergency-water/',
            'https://www.avonmoor.co.uk/contact/',
            'https://www.avonmoor.co.uk/privacy/',
        ])


    def test_emergency_page_and_faq_schema(self):
        response = self.client.get('/emergency-water/')
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertEqual(len(re.findall(r'<h1\b', html)), 1)
        self.assertContains(response, 'Emergency Drinking Water Kits &amp; Rainwater Purification | Avonmoor')
        self.assertContains(response, 'not yet available to order')
        for interest in ('emergency-kit-1000l', 'tank-resilience-addon'):
            self.assertContains(response, f'/contact/?interest={interest}')
            prefilled = self.client.get(f'/contact/?interest={interest}')
            self.assertEqual(prefilled.context['form']['subject'].value(), interest)
        schemas = re.findall(r'<script type="application/ld\+json">\s*(.*?)\s*</script>', html.split('</head>')[0], re.S)
        schema = json.loads(schemas[0])
        self.assertEqual(schema['@type'], 'FAQPage')
        self.assertEqual(len(schema['mainEntity']), 3)
        for faq in schema['mainEntity']:
            self.assertIn(faq['name'], unescape(html))
            self.assertIn(faq['acceptedAnswer']['text'], unescape(html))
        self.assertContains(self.client.get('/rainwater-harvesting/'), 'href="/emergency-water/"')
        self.assertContains(self.client.get('/'), 'href="/emergency-water/"')

    @patch('contact.views.send_branded_notification')
    def test_uk_wide_kit_enquiry_preserves_product_interest(self, notify):
        response = self.client.post('/contact/?interest=emergency-kit-1000l', {
            'name': 'Example Customer', 'email': 'customer@example.com',
            'phone_number': '', 'postcode': 'W1A 1AA',
            'subject': 'emergency-kit-1000l', 'message': 'Please register my interest.',
        })
        self.assertRedirects(response, '/contact/?success=1')
        enquiry = Contact.objects.get()
        self.assertEqual(enquiry.subject, 'Rainwater Harvesting')
        self.assertIn('Home Emergency Water Kit (pre-launch)', enquiry.message)
        self.assertIn('Home Emergency Water Kit', notify.call_args.kwargs['subject'])

    def test_tank_resilience_remains_local(self):
        data = {'name': 'Example Customer', 'email': 'customer@example.com',
                'phone_number': '', 'postcode': 'W1A 1AA',
                'subject': 'tank-resilience-addon', 'message': 'Please register my interest.'}
        self.assertIn('postcode', ContactForm(data=data).errors)
        data['postcode'] = 'TQ10 9AB'
        form = ContactForm(data=data)
        self.assertTrue(form.is_valid(), form.errors)

    def test_homepage_presents_both_service_routes(self):
        response = self.client.get('/')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Garden &amp; Property Maintenance')
        self.assertContains(response, 'Rainwater Harvesting')
        self.assertContains(response, '/garden-property-maintenance/')
        self.assertContains(response, '/rainwater-harvesting/')
        self.assertContains(response, 'avonmoor-master-horizontal-light.svg')
        self.assertNotContains(response, 'gateway-number')
        self.assertIsNotNone(finders.find('img/rainwater-country-house.webp'))

    def test_core_page_seo_metadata_and_single_h1(self):
        cases = (
            ("/",
             "Garden & Property Maintenance + Rainwater Harvesting | South Devon | Avonmoor",
             "Practical garden maintenance, property repairs, and bespoke rainwater harvesting systems in South Brent, Buckfastleigh, Ivybridge, and across South Devon."),
            ("/garden-property-maintenance/",
             "Garden & Property Maintenance in South Brent, Ivybridge & Buckfastleigh | Avonmoor",
             "Reliable local gardener and handyman services in South Brent (TQ10), Buckfastleigh (TQ11), and Ivybridge (PL21). Mowing, hedge cutting, clearances, and property repairs."),
            ("/rainwater-harvesting/",
             "Rainwater Harvesting Design & Installation in South Devon | Avonmoor",
             "Capture and store roof rainwater for garden irrigation, grounds, and non-potable use across South Devon. Measure your roof with our free Met Office rainfall calculator."),
        )
        for path, title, description in cases:
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                html = response.content.decode()
                self.assertEqual(len(re.findall(r'<h1\b', html)), 1)
                self.assertEqual(unescape(re.search(r'<title>(.*?)</title>', html).group(1)), title)
                self.assertEqual(unescape(re.search(r'<meta name="description" content="([^"]*)">', html).group(1)), description)
                self.assertEqual(unescape(re.search(r'<meta property="og:title" content="([^"]*)">', html).group(1)), title)
                self.assertEqual(unescape(re.search(r'<meta property="og:description" content="([^"]*)">', html).group(1)), description)

    def test_local_business_schema_is_in_home_and_contact_head_only(self):
        for path in ('/', '/contact/', '/garden-property-maintenance/', '/rainwater-harvesting/', '/privacy/'):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                html = response.content.decode()
                self.assertEqual(len(re.findall(r'<h1\b', html)), 1)
                head = html.split('</head>', 1)[0]
                schemas = re.findall(r'<script type="application/ld\+json">\s*(.*?)\s*</script>', head, re.S)
                if path in ('/', '/contact/'):
                    self.assertEqual(len(schemas), 1)
                    schema = json.loads(schemas[0])
                    self.assertEqual(schema['@type'], 'LocalBusiness')
                    self.assertEqual(schema['name'], 'Avonmoor')
                    self.assertEqual(schema['url'], 'https://www.avonmoor.co.uk')
                    self.assertEqual(schema['email'], 'hello@avonmoor.co.uk')
                    self.assertEqual(schema['telephone'], '+441364223349')
                    self.assertEqual(schema['address']['addressLocality'], 'South Brent')
                    self.assertEqual(schema['address']['addressRegion'], 'Devon')
                    self.assertEqual(schema['address']['addressCountry'], 'United Kingdom')
                    self.assertEqual(schema['areaServed'], ['South Brent', 'Buckfastleigh', 'Ivybridge', 'Totnes', 'South Hams', 'South Devon'])
                else:
                    self.assertEqual(schemas, [])

    def test_new_sections_and_calculator_link(self):
        home = self.client.get('/')
        self.assertContains(home, 'How much rainwater is your roof losing?')
        self.assertContains(home, 'href="/rainwater-calculator/"')
        garden = self.client.get('/garden-property-maintenance/')
        self.assertContains(garden, 'Ugborough, Diptford, Rattery and Dean Prior')
        water = self.client.get('/rainwater-harvesting/')
        self.assertContains(water, 'Where harvested rainwater makes the biggest difference')
        self.assertContains(water, 'Properties on private water supplies')
        self.assertContains(water, 'href="/contact/?service=rainwater"')

    def test_footer_preserves_all_socials_and_roman_year(self):
        response = self.client.get('/')

        for social in ('Facebook', 'Instagram', 'YouTube', 'TikTok'):
            self.assertContains(response, social)
        self.assertContains(response, '© AVONMOOR MMXXVI')

    def test_rainwater_page_links_to_calculator(self):
        response = self.client.get('/rainwater-harvesting/')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '/rainwater-calculator/')

    def test_garden_property_page_loads(self):
        response = self.client.get('/garden-property-maintenance/')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Garden &amp; Property Maintenance in South Brent &amp; South Devon')
        self.assertContains(response, 'South Brent')
        self.assertNotContains(response, 'Non-gas')

    def test_contact_page_loads(self):
        response = self.client.get('/contact/')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Tell us what you need.')
        self.assertNotIn('South Brent', response.content.decode().split('<body', 1)[1])
        self.assertContains(response, 'css/contact.css?v=20261226-2')
        self.assertNotContains(response, '<p class="eyebrow">Avonmoor</p>')
        self.assertContains(
            response,
            'Garden, Property and Other enquiries: TQ10, TQ11 and PL21.',
        )

    def test_rainwater_page_uses_new_service_message_and_image(self):
        response = self.client.get('/rainwater-harvesting/')

        self.assertContains(response, 'Rainwater Harvesting Design &amp; Installation in South Devon')
        stylesheet = finders.find('css/contact.css')
        with open(stylesheet, encoding='utf-8') as css_file:
            self.assertIn('rainwater-country-house.webp', css_file.read())

    def test_public_and_admin_pages_use_avonmoor_favicon(self):
        for path in ('/', '/contact/', '/admin/login/'):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertContains(response, 'img/favicon.ico')
                self.assertContains(response, 'img/favicon-32x32.png')

    @patch(
        'contact.views.send_branded_notification',
        side_effect=OSError('SMTP unavailable'),
    )
    def test_contact_submission_survives_email_outage(self, _notification):
        response = self.client.post('/contact/', data={
            'name': 'Test Customer',
            'email': 'customer@example.com',
            'phone_number': '',
            'postcode': 'TQ10 9AB',
            'subject': 'Rainwater Harvesting',
            'message': 'Please contact me about a rainwater system.',
        })

        self.assertRedirects(response, '/contact/?success=1')
        self.assertEqual(Contact.objects.count(), 1)

        success_response = self.client.get(response.url)
        self.assertContains(success_response, 'your enquiry has been received')

    def test_rainwater_enquiry_email_is_clear_and_blue(self):
        self.client.post('/contact/', data={
            'name': 'Test Customer',
            'email': 'customer@example.com',
            'phone_number': '07123 456 789',
            'postcode': 'TQ10 9AB',
            'subject': 'Rainwater Harvesting',
            'message': 'Please assess the house for a rainwater system.',
        })

        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]
        self.assertEqual(
            email.subject,
            'RAINWATER ENQUIRY — Rainwater Harvesting — TQ109AB — '
            'Test Customer',
        )
        self.assertEqual(email.reply_to, ['customer@example.com'])
        self.assertIn('CUSTOMER MESSAGE', email.body)
        self.assertIn(
            'Please assess the house for a rainwater system.', email.body
        )
        html = email.alternatives[0][0]
        self.assertIn('#30569A', html)
        self.assertIn('Rainwater Harvesting', html)
        self.assertIn('07123 456 789', html)

    def test_garden_enquiry_email_uses_garden_green(self):
        self.client.post('/contact/', data={
            'name': 'Garden Customer',
            'email': 'garden@example.com',
            'phone_number': '',
            'postcode': 'TQ10 9AB',
            'subject': 'Garden',
            'message': 'Please quote for regular garden maintenance.',
        })

        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]
        self.assertIn('GARDEN & PROPERTY ENQUIRY', email.subject)
        self.assertIn('#344C3F', email.alternatives[0][0])
        self.assertIn('Not supplied', email.body)

    def test_postcode_is_required_and_phone_is_optional(self):
        form = ContactForm(data={
            'name': 'Test Customer',
            'email': 'customer@example.com',
            'phone_number': '',
            'postcode': 'TQ10 9AB',
            'subject': 'Garden',
            'message': 'Please contact me about some garden work.',
        })

        self.assertTrue(form.is_valid(), form.errors)
        self.assertTrue(form.fields['postcode'].required)
        self.assertFalse(form.fields['phone_number'].required)

    def test_blank_postcode_is_rejected_without_server_error(self):
        form = ContactForm(data={
            'name': 'Test Customer',
            'email': 'customer@example.com',
            'phone_number': '',
            'postcode': '',
            'subject': 'Garden',
            'message': 'Please contact me about some garden work.',
        })

        self.assertFalse(form.is_valid())
        self.assertIn('postcode', form.errors)

    def test_invalid_phone_is_rejected_when_supplied(self):
        form = ContactForm(data={
            'name': 'Test Customer',
            'email': 'customer@example.com',
            'phone_number': '12345',
            'postcode': 'TQ10 9AB',
            'subject': 'Garden',
            'message': 'Please contact me about some garden work.',
        })

        self.assertFalse(form.is_valid())
        self.assertIn('phone_number', form.errors)

    def test_local_services_accept_only_local_postcode_districts(self):
        for postcode in ('TQ10 9AB', 'TQ11 0NA', 'PL21 0PF'):
            with self.subTest(postcode=postcode):
                form = ContactForm(data={
                    'name': 'Test Customer',
                    'email': 'customer@example.com',
                    'phone_number': '',
                    'postcode': postcode,
                    'subject': 'Garden',
                    'message': 'Please contact me about some garden work.',
                })

                self.assertTrue(form.is_valid(), form.errors)

    def test_broad_postcode_is_rejected_for_local_services(self):
        for subject in ('Garden', 'Property', 'Other'):
            with self.subTest(subject=subject):
                form = ContactForm(data={
                    'name': 'Test Customer',
                    'email': 'customer@example.com',
                    'phone_number': '',
                    'postcode': 'TQ2 7JH',
                    'subject': subject,
                    'message': 'Please contact me about this service enquiry.',
                })

                self.assertFalse(form.is_valid())
                self.assertIn('postcode', form.errors)

    def test_rainwater_enquiry_retains_broad_postcode_coverage(self):
        for postcode in ('TQ1 1AG', 'TQ2 7JH'):
            with self.subTest(postcode=postcode):
                form = ContactForm(data={
                    'name': 'Test Customer',
                    'email': 'customer@example.com',
                    'phone_number': '',
                    'postcode': postcode,
                    'subject': 'Rainwater Harvesting',
                    'message': 'Please contact me about a rainwater system.',
                })

                self.assertTrue(form.is_valid(), form.errors)

    def test_rainwater_enquiry_rejects_postcodes_outside_broad_area(self):
        form = ContactForm(data={
            'name': 'Test Customer',
            'email': 'customer@example.com',
            'phone_number': '',
            'postcode': 'EX1 1AA',
            'subject': 'Rainwater Harvesting',
            'message': 'Please contact me about a rainwater system.',
        })

        self.assertFalse(form.is_valid())
        self.assertIn('postcode', form.errors)

    def test_torquay_postcode_is_still_rejected_for_garden_work(self):
        form = ContactForm(data={
            'name': 'Test Customer',
            'email': 'customer@example.com',
            'phone_number': '',
            'postcode': 'TQ1 1AG',
            'subject': 'Garden',
            'message': 'Please contact me about some garden work.',
        })

        self.assertFalse(form.is_valid())
        self.assertIn('postcode', form.errors)

    def test_contact_subjects_are_separate_and_include_rainwater(self):
        form = ContactForm()
        choices = [value for value, _label in form.fields['subject'].choices]

        self.assertEqual(
            choices,
            ['', 'Garden', 'Property', 'Rainwater Harvesting', 'Other', 'emergency-kit-1000l', 'tank-resilience-addon'],
        )

    def test_rainwater_subject_is_valid(self):
        form = ContactForm(data={
            'name': 'Test Customer',
            'email': 'customer@example.com',
            'phone_number': '07123 456 789',
            'postcode': 'TQ10 9AB',
            'subject': 'Rainwater Harvesting',
            'message': 'Please contact me about a rainwater system.',
        })

        self.assertTrue(form.is_valid(), form.errors)

    def test_contact_page_can_preselect_service(self):
        response = self.client.get('/contact/?service=rainwater')

        self.assertEqual(
            response.context['form']['subject'].value(),
            'Rainwater Harvesting',
        )

    def test_privacy_notice_explains_calculator_and_postcode_fallback(self):
        response = self.client.get('/privacy/')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Company Information &amp; Privacy')
        self.assertContains(response, 'Company number 15569989')
        self.assertContains(response, 'Victoria Cottage')
        self.assertContains(response, 'Avonmoor Ltd, company number 15569989, is the data controller')
        self.assertContains(response, 'held in an essential website session for up to one hour')
        self.assertContains(response, 'Postcodes.io')
        self.assertContains(response, 'linked to the resulting survey')
        self.assertContains(response, 'No automated mailing list')

    def test_site_footer_links_to_privacy_notice(self):
        response = self.client.get('/')

        self.assertContains(response, 'href="/privacy/"')

    def test_public_canonicals_exclude_campaign_and_service_parameters(self):
        for path in ('/', '/garden-property-maintenance/', '/rainwater-harvesting/',
                     '/emergency-water/', '/contact/', '/privacy/', '/rainwater-calculator/'):
            with self.subTest(path=path):
                response = self.client.get(path + '?utm_source=beacon&service=garden')
                self.assertContains(response, f'<link rel="canonical" href="https://www.avonmoor.co.uk{path}">', html=True)
        self.assertContains(self.client.get('/contact/?success=1'),
                            '<link rel="canonical" href="https://www.avonmoor.co.uk/contact/">', html=True)

    def test_service_specific_ctas(self):
        garden = self.client.get('/garden-property-maintenance/')
        self.assertContains(garden, 'Request a garden maintenance quote')
        self.assertContains(garden, 'href="/contact/?service=garden"')
        self.assertContains(garden, 'href="/contact/?service=property"')
        self.assertEqual(self.client.get('/contact/?service=property').context['form']['subject'].value(), 'Property')

    def test_contact_requires_at_least_one_valid_reply_route(self):
        data = {'name': 'Test Customer', 'email': '', 'phone_number': '',
                'postcode': 'TQ10 9AB', 'subject': 'Garden',
                'message': 'Please quote for maintenance.'}
        form = ContactForm(data=data)
        self.assertFalse(form.is_valid())
        self.assertIn('email address or phone number', str(form.non_field_errors()))
        form = ContactForm(data=dict(data, phone_number='07123 456 789'))
        self.assertTrue(form.is_valid(), form.errors)
        form = ContactForm(data=dict(data, email='customer@example.com'))
        self.assertTrue(form.is_valid(), form.errors)
        form = ContactForm(data=dict(data, phone_number='12345'))
        self.assertFalse(form.is_valid())
        self.assertIn('phone_number', form.errors)

    def test_phone_only_enquiry_saves_and_sends_notification(self):
        self.client.cookies['avonmoor_analytics_v1'] = 'allow'
        response = self.client.post('/contact/?service=garden', {
            'name': 'Test Customer', 'email': '', 'phone_number': '07123 456 789',
            'postcode': 'TQ10 9AB', 'subject': 'Garden',
            'message': 'Please quote for regular maintenance.',
        })
        self.assertRedirects(response, '/contact/?success=1', fetch_redirect_response=False)
        enquiry = Contact.objects.get()
        self.assertEqual(enquiry.email, '')
        self.assertEqual(enquiry.phone_number, '07123 456 789')
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].reply_to, [])
        self.assertIn('07123 456 789', mail.outbox[0].body)
        self.assertContains(self.client.get(response.url), 'data-event="avonmoor_garden_enquiry"')
        self.assertNotContains(self.client.get(response.url), 'data-event="avonmoor_garden_enquiry"')

    def test_mobile_hero_assets_are_available(self):
        for filename in ('img/house-mobile.webp', 'img/rainwater-country-house-mobile.webp'):
            self.assertIsNotNone(finders.find(filename))
