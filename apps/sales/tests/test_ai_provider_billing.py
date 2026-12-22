"""AI provider out of credit (provider_billing): classification and the per-build request stop.

Synthetic provider errors only: no database, credentials or network.
"""
import threading
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from apps.sales import technical_proposal_authoring as authoring
from apps.sales.email_ai_provider import _provider_error, analyze_technical_proposal_sources

PRIVATE = 'private-tender-text synthetic-sales-key'


def provider_error(name, body=None, code=None):
    """An SDK-shaped exception: class name plus the parsed error body the SDKs attach."""
    error = type(name, (Exception,), {})(PRIVATE)
    error.body = body
    if code is not None:
        error.code = code
    return error


def anthropic_body(kind, message):
    return {'type': 'error', 'error': {'type': kind, 'message': message}}


CREDIT = 'Your credit balance is too low to access the Anthropic API. Please go to Plans & Billing.'


class BillingClassificationTests(SimpleTestCase):
    def test_anthropic_insufficient_credit_is_billing(self):
        self.assertEqual(_provider_error(provider_error(
            'BadRequestError', anthropic_body('invalid_request_error', CREDIT))), 'provider_billing')
        # Anthropic's dedicated billing error type (HTTP 402), whatever the SDK class.
        self.assertEqual(_provider_error(provider_error(
            'APIStatusError', anthropic_body('billing_error', 'Billing problem'))), 'provider_billing')

    def test_other_400_responses_stay_provider_request(self):
        for message in ('max_tokens: must be at most 64000', 'messages: text content blocks must be non-empty', ''):
            with self.subTest(message=message):
                self.assertEqual(_provider_error(provider_error(
                    'BadRequestError', anthropic_body('invalid_request_error', message))), 'provider_request')
        self.assertEqual(_provider_error(provider_error('BadRequestError')), 'provider_request')
        self.assertEqual(_provider_error(provider_error('BadRequestError', body='not a dict')), 'provider_request')
        # The phrase alone is not enough on another error class or type.
        self.assertEqual(_provider_error(provider_error(
            'NotFoundError', anthropic_body('not_found_error', CREDIT))), 'provider_request')

    def test_openai_insufficient_quota_is_billing_but_rate_limit_is_not(self):
        quota = {'message': 'You exceeded your current quota', 'type': 'insufficient_quota', 'code': 'insufficient_quota'}
        self.assertEqual(_provider_error(provider_error('RateLimitError', quota, 'insufficient_quota')), 'provider_billing')
        limited = {'message': 'Rate limit reached', 'type': 'requests', 'code': 'rate_limit_exceeded'}
        self.assertEqual(_provider_error(provider_error('RateLimitError', limited, 'rate_limit_exceeded')),
                         'provider_rate_limit')

    def test_existing_categories_are_unchanged(self):
        for name, code in (('APITimeoutError', 'provider_timeout'), ('AuthenticationError', 'provider_authentication'),
                           ('PermissionDeniedError', 'provider_permission'), ('RateLimitError', 'provider_rate_limit'),
                           ('UnprocessableEntityError', 'provider_request'), ('APIConnectionError', 'provider_unavailable')):
            with self.subTest(name=name):
                self.assertEqual(_provider_error(provider_error(name, anthropic_body('api_error', 'x'))), code)


@override_settings(
    SALES_EMAIL_AI_ENABLED=True, SALES_EMAIL_AI_PROVIDER='anthropic',
    SALES_EMAIL_AI_MODEL='billing-test-model', SALES_EMAIL_AI_API_KEY='synthetic-sales-key',
    SALES_EMAIL_AI_TIMEOUT_SECONDS=12, SALES_EMAIL_AI_MAX_OUTPUT_TOKENS=3500,
)
class BillingTransportTests(SimpleTestCase):
    def test_billing_result_exposes_no_provider_detail_or_key(self):
        error = provider_error('BadRequestError', anthropic_body('invalid_request_error', f'{CREDIT} {PRIVATE}'))
        with patch('apps.core.ai_credentials._provider_record', return_value=None), \
                patch('anthropic.Anthropic') as constructor, self.assertNoLogs('apps.sales', level='WARNING'):
            constructor.return_value.__enter__.return_value.messages.create.side_effect = error
            result = analyze_technical_proposal_sources({'excerpts': []}, authoring.BLOCK_SCHEMA, instructions='Write.')
        self.assertEqual((result['status'], result['error_code']), ('failed', 'provider_billing'))
        self.assertNotIn('credit balance', str(result))
        self.assertNotIn('synthetic-sales-key', str(result))
        self.assertNotIn('private-tender-text', str(result))


class ProviderStopTests(SimpleTestCase):
    def setUp(self):
        delay = patch.object(authoring, 'RETRY_DELAY_SECONDS', 0)
        delay.start()
        self.addCleanup(delay.stop)

    def test_billing_error_stops_every_later_request_of_the_build(self):
        stop = authoring.ProviderStop()
        billing = {'status': 'failed', 'error_code': 'provider_billing', 'proposal': None}
        with patch('apps.sales.email_ai_provider.analyze_technical_proposal_sources', return_value=billing) as provider:
            first = authoring._call({}, {}, 'Write.', stop=stop)
            later = [authoring._call({}, {}, 'Write.', stop=stop) for _ in range(3)]
        self.assertEqual(first['error_code'], 'provider_billing')
        self.assertTrue(stop.tripped)
        self.assertEqual(provider.call_count, 1)              # no retry, nothing sent after the stop
        self.assertTrue(all(item['error_code'] == 'provider_billing' and item['not_sent'] for item in later))

    def test_other_failures_do_not_stop_the_build(self):
        stop = authoring.ProviderStop()
        for code in ('provider_request', 'provider_timeout', 'provider_authentication', 'invalid_response'):
            with self.subTest(code=code), patch('apps.sales.email_ai_provider.analyze_technical_proposal_sources',
                                                return_value={'status': 'failed', 'error_code': code}):
                authoring._call({}, {}, 'Write.', stop=stop)
        self.assertFalse(stop.tripped)

    def test_a_separate_build_is_not_stopped(self):
        stopped = authoring.ProviderStop()
        stopped.trip()
        completed = {'status': 'completed', 'proposal': {'blocks': []}}
        with patch('apps.sales.email_ai_provider.analyze_technical_proposal_sources', return_value=completed) as provider:
            self.assertEqual(authoring._call({}, {}, 'Write.', stop=authoring.ProviderStop())['status'], 'completed')
            self.assertEqual(authoring._call({}, {}, 'Write.')['status'], 'completed')   # no stop: unchanged
        self.assertEqual(provider.call_count, 2)

    def test_requests_already_in_flight_finish_and_keep_their_result(self):
        stop = authoring.ProviderStop()
        in_flight, release = threading.Event(), threading.Event()

        def provider(payload, schema, *, instructions='', output_token_limit=3500):
            if payload['name'] == 'slow':
                in_flight.set()
                release.wait(5)
                return {'status': 'completed', 'proposal': {'blocks': ['kept']}}
            return {'status': 'failed', 'error_code': 'provider_billing', 'proposal': None}

        results = {}
        with patch('apps.sales.email_ai_provider.analyze_technical_proposal_sources', side_effect=provider) as mocked:
            slow = threading.Thread(target=lambda: results.update(slow=authoring._call({'name': 'slow'}, {}, 'W', stop=stop)))
            slow.start()
            self.assertTrue(in_flight.wait(5))
            results['billing'] = authoring._call({'name': 'billing'}, {}, 'W', stop=stop)   # trips the stop
            results['after'] = authoring._call({'name': 'after'}, {}, 'W', stop=stop)       # not sent
            release.set()
            slow.join(5)
        self.assertEqual(results['slow'], {'status': 'completed', 'proposal': {'blocks': ['kept']}})
        self.assertEqual(results['billing']['error_code'], 'provider_billing')
        self.assertTrue(results['after']['not_sent'])
        self.assertEqual(mocked.call_count, 2)

    def test_transient_retry_is_skipped_once_the_build_is_stopped(self):
        stop = authoring.ProviderStop()
        calls = []

        def provider(payload, schema, *, instructions='', output_token_limit=3500):
            calls.append(1)
            stop.trip()   # another part of the build hit the billing error meanwhile
            return {'status': 'failed', 'error_code': 'provider_timeout', 'proposal': None}

        with patch('apps.sales.email_ai_provider.analyze_technical_proposal_sources', side_effect=provider):
            result = authoring._call({}, {}, 'Write.', stop=stop)
        self.assertEqual(result['error_code'], 'provider_timeout')
        self.assertEqual(len(calls), 1)
