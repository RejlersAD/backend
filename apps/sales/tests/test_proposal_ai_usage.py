"""AI usage evidence of a Technical Proposal build: every provider request is recorded with its
provider, model, outcome, reported tokens and estimated cost, in the version and in the AI budget
ledger. Synthetic provider answers only: no credentials or network."""
import threading
import uuid
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase

from apps.ai_budget.models import AISpend
from apps.sales import technical_proposal_authoring as authoring
from apps.sales.proposal_engine_service import AI_SPEND_SOURCE, _record_ai_spend

PROVIDER = 'apps.sales.email_ai_provider.analyze_technical_proposal_sources'


def answer(status='completed', error_code='', tokens=(1000, 500), model='claude-sonnet-5-5'):
    usage = ({'available': True, 'input_tokens': tokens[0], 'output_tokens': tokens[1]} if tokens
             else {'available': False, 'input_tokens': None, 'output_tokens': None})
    return {'status': status, 'error_code': error_code, 'provider': 'anthropic', 'model': model,
            'proposal': {'blocks': []} if status == 'completed' else None, 'usage': usage}


class AIUsageRecordTests(SimpleTestCase):
    def setUp(self):
        delay = patch.object(authoring, 'RETRY_DELAY_SECONDS', 0)
        delay.start()
        self.addCleanup(delay.stop)

    def test_each_request_records_model_tokens_and_cost(self):
        stop = authoring.ProviderStop()
        with patch(PROVIDER, return_value=answer()):
            authoring._call({}, {}, 'Write.', stop=stop)
            authoring._call({}, {}, 'Write.', stop=stop)
        usage = authoring.ai_usage_summary(stop.calls)
        # claude-sonnet-5-5: $2 input / $10 output per 1M tokens -> 0.002 + 0.005 per request.
        self.assertEqual((usage['requests'], usage['completed'], usage['failed']), (2, 2, 0))
        self.assertEqual((usage['input_tokens'], usage['output_tokens']), (2000, 1000))
        self.assertEqual(Decimal(usage['cost_usd']), Decimal('0.014'))
        self.assertEqual(usage['models'], [{'provider': 'anthropic', 'model': 'claude-sonnet-5-5', 'requests': 2,
                                            'input_tokens': 2000, 'output_tokens': 1000, 'cost_usd': '0.014000'}])
        self.assertEqual(usage['pricing'], authoring.PRICING_NOTE)

    def test_retries_are_counted_as_separate_requests(self):
        stop = authoring.ProviderStop()
        answers = iter([answer('failed', 'provider_timeout', tokens=None), answer(),
                        answer('failed', 'provider_incomplete', tokens=(900, 3500)), answer(tokens=(900, 300))])
        with patch(PROVIDER, side_effect=lambda *a, **k: next(answers)) as provider:
            authoring._call({}, {}, 'Write.', stop=stop)   # timeout, then one retry
            authoring._call({}, {}, 'Write.', stop=stop)   # output cap, then one shorter retry
        usage = authoring.ai_usage_summary(stop.calls)
        self.assertEqual(provider.call_count, 4)
        self.assertEqual((usage['requests'], usage['completed'], usage['failed'], usage['usage_unreported']),
                         (4, 2, 2, 1))
        self.assertEqual(usage['errors'], {'provider_timeout': 1, 'provider_incomplete': 1})
        self.assertEqual((usage['input_tokens'], usage['output_tokens']), (2800, 4300))   # paid output of the cut answer counts

    def test_requests_never_sent_are_not_recorded(self):
        stop = authoring.ProviderStop()
        with patch(PROVIDER, return_value={'status': 'unavailable', 'error_code': 'configuration_missing',
                                           'provider': 'anthropic', 'model': ''}):
            authoring._call({}, {}, 'Write.', stop=stop)    # not configured: nothing sent, stop trips
        authoring._call({}, {}, 'Write.', stop=stop)        # stopped: not sent
        self.assertEqual(stop.calls, [])
        usage = authoring.ai_usage_summary(stop.calls)
        self.assertEqual((usage['requests'], usage['cost_usd'], usage['models']), (0, '0', []))

    def test_a_no_ai_build_records_zero_requests_and_zero_cost(self):
        usage = authoring.ai_usage_summary([])
        self.assertEqual((usage['requests'], usage['input_tokens'], usage['output_tokens'], usage['cost_usd']),
                         (0, 0, 0, '0'))

    def test_parallel_requests_are_all_recorded(self):
        stop = authoring.ProviderStop()
        with patch(PROVIDER, return_value=answer()):
            threads = [threading.Thread(target=authoring._call, args=({}, {}, 'W'), kwargs={'stop': stop})
                       for _ in range(12)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(5)
        self.assertEqual(len(stop.calls), 12)

    def test_call_without_a_build_stop_is_unchanged(self):
        with patch(PROVIDER, return_value=answer()):
            self.assertEqual(authoring._call({}, {}, 'Write.')['status'], 'completed')


class AISpendLedgerTests(TestCase):
    def setUp(self):
        self.actor = get_user_model().objects.create_user('ai-usage-preparer', email='ai-usage@example.test')
        self.job = SimpleNamespace(pk=uuid.uuid4())

    def test_requests_with_tokens_are_charged_to_the_ai_budget_ledger(self):
        calls = [authoring.ai_call_record(answer()), authoring.ai_call_record(answer(tokens=(2000, 1000))),
                 authoring.ai_call_record(answer('failed', 'provider_timeout', tokens=None))]
        _record_ai_spend(calls, self.actor, self.job)
        rows = AISpend.objects.filter(source=AI_SPEND_SOURCE, request_id=str(self.job.pk)).order_by('tokens_input')
        self.assertEqual([(r.model, r.tokens_input, r.tokens_output) for r in rows],
                         [('claude-sonnet-5-5', 1000, 500), ('claude-sonnet-5-5', 2000, 1000)])
        self.assertEqual(sum(r.cost_usd for r in rows), Decimal('0.021'))
        self.assertTrue(all(r.user_id == self.actor.pk and r.project_id is None and r.provider == 'anthropic'
                            for r in rows))

    def test_a_ledger_failure_never_stops_the_build(self):
        with patch('apps.ai_budget.services.record', side_effect=RuntimeError('ledger down')), \
                self.assertLogs('apps.sales.proposal_engine_service', level='ERROR'):
            _record_ai_spend([authoring.ai_call_record(answer())], self.actor, self.job)
        self.assertFalse(AISpend.objects.exists())


class TailoredEngineFlagTests(SimpleTestCase):
    """The tender-specific engine is on unless the deployment turns it off explicitly."""

    def enabled(self, value):
        import os

        from apps.sales.proposal_engine_service import tailored_engine_enabled

        env = {k: v for k, v in os.environ.items() if k != 'RADAI_TAILORED_PROPOSALS'}
        if value is not None:
            env['RADAI_TAILORED_PROPOSALS'] = value
        with patch.dict(os.environ, env, clear=True):
            return tailored_engine_enabled()

    def test_unset_turns_the_engine_on(self):
        self.assertTrue(self.enabled(None))

    def test_on_values_with_case_spaces_or_quotes(self):
        for value in ('1', 'true', 'TRUE', ' yes ', 'on', '"1"', "'1'"):
            self.assertTrue(self.enabled(value), value)

    def test_off_values_and_the_empty_value(self):
        for value in ('0', 'false', 'off', 'no', '', '  '):
            self.assertFalse(self.enabled(value), value)