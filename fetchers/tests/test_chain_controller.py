"""Offline relay failure paths; never dispatch to GitHub in tests."""
from datetime import datetime, timezone
from pathlib import Path
import io
from http.client import IncompleteRead
import os
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import chain_controller as chain


NOW = datetime(2026, 11, 6, tzinfo=timezone.utc)


def record(identifier, workflow, title='', status='completed', **extra):
    return dict(id=identifier, path='.github/workflows/' + workflow,
                display_title=title, status=status, conclusion='success',
                head_branch='main', event='workflow_dispatch', run_attempt=1,
                created_at=NOW.isoformat(), **extra)


class FakeAPI:
    def __init__(self):
        self.active = True
        self.rows = [record(10, chain.RELAY, 'Relay seed', 'in_progress')]
        self.rows[0]['event'] = 'schedule'
        self.posts = []
        self.lost_response = False
        self.absent_response = False
        self.incomplete = False
        self.incomplete_reads = 0   # Transiently inconsistent listings before recovery.
        self.hidden_reads = 0       # Filtered listings that do not yet show a new dispatch.
        self.overflow = False
        self.calls = []
        self.return_run_id = False  # POST body carries workflow_run_id (newer API behaviour).
        self.hidden_ids = set()     # Created runs that filtered listings never show.
        self.id_404_reads = 0       # By-ID reads that 404 before the run becomes readable.
        self.failed_posts = set()   # Workflows whose POST fails and creates nothing.
        self.post_failures = {}     # Workflow -> how many of its next POSTs fail that way.
        self.stuck_ids = set()      # Created runs whose run-name is never evaluated.

    def request(self, method, path, payload=None):
        self.calls.append((method, path))
        parsed = urlsplit(path)
        if parsed.path.endswith('/dispatches'):
            self.posts.append((path, payload))
            workflow = parsed.path.split('/')[-2]
            inputs = payload['inputs']
            identifier = 100 + len(self.posts)
            if workflow == chain.PUBLISH:
                title = 'Pages chain ' + inputs['chain_request_id']
            elif inputs.get('relay_request_id'):
                title = 'Relay ' + inputs['relay_request_id']
            else:
                title = chain.SEED_TITLE + str(identifier)
            if identifier in self.stuck_ids:
                title = chain.RELAY_NAME
            item = record(identifier, workflow, title, 'queued')
            if self.post_failures.get(workflow):
                self.post_failures[workflow] -= 1
                raise chain.RelayError('api_transport_or_retry_exhausted')
            if workflow in self.failed_posts:
                raise chain.RelayError('api_transport_or_retry_exhausted')
            if not self.absent_response:
                self.rows.append(item)
            if self.lost_response:
                raise chain.RelayError('transport_unknown')
            return {'workflow_run_id': item['id']} if self.return_run_id else None
        if '/runs/' in parsed.path:
            identifier = int(parsed.path.split('/')[-1])
            if identifier > 100 and self.id_404_reads:
                self.id_404_reads -= 1
                raise chain.RelayError('api_http_404')
            found = [r.copy() for r in self.rows if r['id'] == identifier]
            if not found:
                raise chain.RelayError('api_http_404')
            return found[0]
        if parsed.path.endswith('/runs'):
            workflow = parsed.path.split('/')[-2]
            query = parse_qs(parsed.query)
            rows = [r.copy() for r in self.rows if r['path'].endswith('/' + workflow)]
            if 'status' in query:
                rows = [r for r in rows if r['status'] == query['status'][0]]
            if 'created' in query:
                since = datetime.fromisoformat(query['created'][0][2:].replace('Z', '+00:00'))
                rows = [r for r in rows if datetime.fromisoformat(r['created_at']) >= since]
                if self.posts and self.hidden_reads:
                    self.hidden_reads -= 1
                    rows = [r for r in rows if r['id'] <= 100]
                rows = [r for r in rows if r['id'] not in self.hidden_ids]
            if self.overflow:
                return {'total_count': 101, 'workflow_runs': rows}
            extra = int(self.incomplete)
            if self.incomplete_reads:
                self.incomplete_reads -= 1
                extra = 1
            return {'total_count': len(rows) + extra, 'workflow_runs': rows}
        return {'path': '.github/workflows/' + chain.RELAY,
                'state': 'active' if self.active else 'disabled_manually'}


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeAPI()
        self.elapsed = 0
        self.messages = []
        self.warnings = []
        self.fallback_warnings = []
        self.env = dict(GITHUB_REPOSITORY='owner/repo', DEFAULT_BRANCH='main',
                        GITHUB_REF='refs/heads/main', GITHUB_RUN_ID='10',
                        GITHUB_RUN_ATTEMPT='1', GITHUB_EVENT_NAME='schedule',
                        CHAIN_REQUEST_ID='', RELAY_REQUEST_ID='')
        self.controller = chain.Controller(self.api, self.env, clock=lambda: self.elapsed,
            sleep=self.sleep, now=lambda: NOW, report=lambda k, v: self.messages.append((k, v)),
            warn=self.warnings.append, fallback_warn=self.fallback_warnings.append)

    def sleep(self, seconds):
        self.assertLessEqual(seconds, 20)
        self.elapsed += seconds

    def publisher(self):
        self.env.update(GITHUB_RUN_ID='80', GITHUB_EVENT_NAME='workflow_dispatch',
                        CHAIN_REQUEST_ID='u10a1', SOURCE_MODE='auto', MODE='refresh', RETENTION_DAYS='15')
        self.api.rows.append(record(80, chain.PUBLISH, 'Pages chain u10a1', 'in_progress'))

    def test_retention_constant_matches_confirmed_policy(self):
        import json
        policy = json.loads((Path(__file__).resolve().parents[1] / 'policies/due-runtime.json').read_text(encoding='utf-8'))
        self.assertEqual(chain.RETENTION_DAYS, str(policy['artifact_retention_days']))
        self.assertEqual(policy['artifact_retention_days'], policy['zip_valid_days'])

    def test_old_seven_day_chain_inputs_are_rejected(self):
        self.publisher()
        self.env['RETENTION_DAYS'] = '7'
        with self.assertRaisesRegex(chain.RelayError, 'invalid_chain_inputs'):
            self.controller.admit()

    def test_normal_round_has_explicit_inputs_and_next_parent(self):
        self.controller.relay()
        self.assertEqual(len(self.api.posts), 2)
        self.assertEqual(self.api.posts[0][1], {'ref': 'main', 'inputs': dict(
            snapshot_source='auto', mode='refresh', snapshot_retention_days='15', chain_request_id='u10a1')})
        self.assertEqual(self.api.posts[1][1]['inputs'], {'relay_request_id': 'r10a1'})
        self.assertEqual(self.elapsed, 600)
        self.assertTrue(any(k == 'next_relay' for k, _ in self.messages))

    def test_busy_does_not_enqueue_update_but_keeps_relay(self):
        self.api.rows.append(record(77, chain.PUBLISH, status='waiting'))
        self.controller.relay()
        self.assertEqual(len(self.api.posts), 1)
        self.assertIn(chain.RELAY, self.api.posts[0][0])
        self.assertTrue(any(k == 'busy' for k, _ in self.messages))

    def test_old_busy_run_is_not_ignored(self):
        self.api.rows.append(record(77, chain.PUBLISH, status='queued'))
        self.api.rows[-1]['created_at'] = '2020-01-01T00:00:00+00:00'
        self.controller.relay()
        self.assertEqual(len(self.api.posts), 1)

    def test_disabled_entry_never_dispatches(self):
        self.api.active = False
        with self.assertRaises(chain.Stopped):
            self.controller.relay()
        self.assertFalse(self.api.posts)

    def test_disabled_during_wait_never_dispatches_next(self):
        def stop(seconds):
            self.sleep(seconds)
            self.api.active = False
        self.controller.sleep = stop
        with self.assertRaises(chain.Stopped):
            self.controller.relay()
        self.assertEqual(len(self.api.posts), 1)
        self.assertLess(self.elapsed, 600)

    def test_cancel_during_wait_does_not_chain_in_finally(self):
        def cancel(_):
            raise KeyboardInterrupt()
        self.controller.sleep = cancel
        with self.assertRaises(KeyboardInterrupt):
            self.controller.relay()
        self.assertEqual(len(self.api.posts), 1)

    def test_stop_immediately_before_post(self):
        original = self.api.request
        def stop(method, path, payload=None):
            result = original(method, path, payload)
            if path.startswith('/actions/workflows/' + chain.PUBLISH + '/runs?'):
                self.api.active = False
            return result
        self.api.request = stop
        with self.assertRaises(chain.Stopped):
            self.controller.dispatch(chain.PUBLISH, dict(chain_request_id='u10a1'), 'Pages chain u10a1', NOW)
        self.assertFalse(self.api.posts)

    def test_lost_response_reconciles_without_second_post(self):
        self.api.lost_response = True
        found = self.controller.dispatch(chain.PUBLISH, dict(chain_request_id='u10a1'),
                                         'Pages chain u10a1', NOW)
        self.assertEqual(found['id'], 101)
        self.assertEqual(len(self.api.posts), 1)

    def test_unknown_response_stops_without_resending(self):
        self.api.lost_response = self.api.absent_response = True
        with self.assertRaisesRegex(chain.RelayError, 'dispatch_unconfirmed'):
            self.controller.dispatch(chain.PUBLISH, dict(chain_request_id='u10a1'), 'Pages chain u10a1', NOW)
        self.assertEqual(len(self.api.posts), 1)
        self.assertEqual(self.elapsed, sum(chain.RECONCILE_DELAYS))
        self.assertLessEqual(self.elapsed, 60)

    def test_slow_listing_after_successful_post_is_confirmed_without_resend(self):
        # Run #27 (2026-11-06): POST created the publisher, but the filtered listing
        # did not show it within the old ~6 second window, so the chain stopped.
        self.api.hidden_reads = 5
        found = self.controller.dispatch(chain.PUBLISH, dict(chain_request_id='u10a1'),
                                         'Pages chain u10a1', NOW)
        self.assertEqual(found['id'], 101)
        self.assertEqual(len(self.api.posts), 1)
        self.assertEqual(self.elapsed, sum(chain.RECONCILE_DELAYS[:5]))
        self.assertIn(('dispatch_confirmed_after_reads', 6), self.messages)

    def test_slow_listing_relay_round_still_hands_off(self):
        self.api.hidden_reads = 3
        self.controller.relay()
        self.assertEqual(len(self.api.posts), 2)
        self.assertTrue(any(k == 'next_relay' for k, _ in self.messages))

    def test_disable_during_reconcile_stops_without_resend(self):
        self.api.lost_response = self.api.absent_response = True
        original = self.sleep
        def stop(seconds):
            original(seconds)
            if self.elapsed >= 6:
                self.api.active = False
        self.controller.sleep = stop
        with self.assertRaises(chain.Stopped):
            self.controller.dispatch(chain.PUBLISH, dict(chain_request_id='u10a1'), 'Pages chain u10a1', NOW)
        self.assertEqual(len(self.api.posts), 1)

    def test_existing_request_reused_without_post(self):
        self.api.rows.append(record(79, chain.PUBLISH, 'Pages chain u10a1'))
        result = self.controller.dispatch(chain.PUBLISH, {}, 'Pages chain u10a1', NOW)
        self.assertEqual(result['id'], 79)
        self.assertFalse(self.api.posts)

    def test_manual_arrives_during_dispatch_preflight(self):
        original = self.api.request
        def arrival(method, path, payload=None):
            result = original(method, path, payload)
            if '/runs?' in path and 'created=' in path and not self.api.posts:
                if not any(row['id'] == 76 for row in self.api.rows):
                    self.api.rows.append(record(76, chain.PUBLISH, 'manual', 'pending'))
            return result
        self.api.request = arrival
        with self.assertRaises(chain.Busy):
            self.controller.dispatch(chain.PUBLISH, {}, 'Pages chain u10a1', NOW)
        self.assertFalse(self.api.posts)

    def test_multiple_matching_requests_stop(self):
        for identifier in (78, 79):
            self.api.rows.append(record(identifier, chain.PUBLISH, 'Pages chain u10a1'))
        with self.assertRaises(chain.RelayError):
            self.controller.dispatch(chain.PUBLISH, {}, 'Pages chain u10a1', NOW)
        self.assertFalse(self.api.posts)

    def test_recent_auto_run_waits_before_new_fetch(self):
        self.api.rows.append(record(79, chain.PUBLISH, 'Pages chain u9a1'))
        self.api.rows[-1]['created_at'] = '2026-11-05T23:55:00+00:00'
        self.controller.relay()
        self.assertEqual(self.elapsed, 600)
        self.assertIn(('cadence_wait_seconds', 300.0), self.messages)

    def test_persistently_incomplete_query_never_posts(self):
        # Since 2026-11-20 the busy check skips the update instead of stopping, but
        # the hand-off's own duplicate check still refuses to POST blind and stops.
        self.api.incomplete = True
        with self.assertRaisesRegex(chain.RelayError, 'incomplete_run_query'):
            self.controller.relay()
        self.assertFalse(self.api.posts)
        self.assertIn('publisher state unknown', dict(self.messages)['update'])
        self.assertEqual(self.elapsed, 600 + sum(chain.LISTING_RETRY_DELAYS))

    def test_transiently_inconsistent_listing_is_reread_then_used(self):
        # Run #49 (2026-11-06): one listing reported total_count != rows and the
        # controller stopped immediately instead of re-reading.
        self.api.incomplete_reads = 2
        self.controller.relay()
        self.assertEqual(len(self.api.posts), 2)
        self.assertEqual(self.elapsed, 600)

    def test_overflowing_listing_is_not_retried(self):
        self.api.overflow = True
        with self.assertRaisesRegex(chain.RelayError, 'incomplete_run_query'):
            self.controller.relay()
        self.assertFalse(self.api.posts)
        self.assertEqual(self.elapsed, 0)

    def test_manual_publisher_works_while_controller_disabled(self):
        self.api.active = False
        self.assertTrue(self.controller.admit())
        self.assertFalse(self.api.calls)

    def test_publisher_accepts_traceable_parent_and_checks_live_state(self):
        self.publisher()
        self.assertTrue(self.controller.admit())
        self.api.active = False
        with self.assertRaises(chain.Stopped):
            self.controller.admit()

    def lagging_listing(self, misses, hidden=(80,)):
        """The first ``misses`` admission listings do not yet show ``hidden`` runs."""
        original = self.controller.matching
        calls = []
        def lagging(*args):
            calls.append(args)
            rows = original(*args)
            return [r for r in rows if r['id'] not in hidden] if len(calls) <= misses else rows
        self.controller.matching = lagging
        return calls

    def test_admission_rereads_until_current_run_is_listed(self):
        # Pages chain #550 (2026-11-10) stopped on the first listing that lacked itself.
        self.publisher()
        calls = self.lagging_listing(2)
        self.assertTrue(self.controller.admit())
        self.assertEqual(len(calls), 3)
        self.assertEqual(self.elapsed, sum(chain.ADMISSION_DELAYS[:2]))
        self.assertIn(('admission_listing_reads', 3), self.messages)

    def test_admission_still_stops_when_current_run_never_appears(self):
        self.publisher()
        calls = self.lagging_listing(99)
        with self.assertRaisesRegex(chain.RelayError, 'current_run_not_in_complete_query'):
            self.controller.admit()
        self.assertEqual(len(calls), len(chain.ADMISSION_DELAYS) + 1)
        self.assertEqual(self.elapsed, sum(chain.ADMISSION_DELAYS))
        self.assertLess(self.elapsed, 60)

    def test_admission_wait_honours_stop_and_late_duplicates(self):
        self.publisher()
        self.lagging_listing(1)
        original = self.sleep
        def stop(seconds):
            original(seconds)
            self.api.active = False
        self.controller.sleep = stop
        with self.assertRaises(chain.Stopped):
            self.controller.admit()
        self.api.active = True
        self.controller.sleep = original
        # An earlier duplicate that only shows up on a later read still stops admission.
        self.api.rows.append(record(79, chain.PUBLISH, 'Pages chain u10a1'))
        calls = self.lagging_listing(1, hidden=(79, 80))
        with self.assertRaisesRegex(chain.Stopped, 'duplicate'):
            self.controller.admit()
        self.assertEqual(len(calls), 2)

    def test_disable_during_admission_query_stops_before_fetch(self):
        self.publisher()
        original = self.controller.matching
        def disable(*args):
            result = original(*args)
            self.api.active = False
            return result
        self.controller.matching = disable
        with self.assertRaises(chain.Stopped):
            self.controller.admit()

    def test_duplicate_and_rerun_are_rejected(self):
        self.publisher()
        self.api.rows.append(record(79, chain.PUBLISH, 'Pages chain u10a1'))
        with self.assertRaisesRegex(chain.Stopped, 'duplicate'):
            self.controller.admit()
        self.api.rows.pop()
        self.env['GITHUB_RUN_ATTEMPT'] = '2'
        with self.assertRaises(chain.Stopped):
            self.controller.admit()

    def test_auto_parent_wrong_branch_attempt_or_input_rejected(self):
        self.publisher()
        for key, value in [('MODE', 'publish'), ('SOURCE_MODE', 'explicit'), ('RETENTION_DAYS', '6'),
                           ('GITHUB_REF', 'refs/heads/other'), ('CHAIN_REQUEST_ID', 'u10a2')]:
            old = self.env[key]
            self.env[key] = value
            with self.subTest(key=key), self.assertRaises(chain.RelayError):
                self.controller.admit()
            self.env[key] = old

    def test_inconsistent_run_identity_is_rejected(self):
        original = self.api.request
        def inconsistent(method, path, payload=None):
            result = original(method, path, payload)
            if path == '/actions/runs/10':
                result['id'] = 11
            return result
        self.api.request = inconsistent
        with self.assertRaises(chain.RelayError):
            self.controller.relay()
        self.publisher()
        with self.assertRaises(chain.RelayError):
            self.controller.admit()

    def test_failed_prior_update_does_not_break_relay(self):
        self.api.rows.append(record(77, chain.PUBLISH, 'Pages chain old'))
        self.api.rows[-1]['conclusion'] = 'failure'
        self.controller.relay()
        self.assertEqual(len(self.api.posts), 2)

    def test_nondefault_controller_never_dispatches(self):
        self.env['GITHUB_REF'] = 'refs/heads/other'
        with self.assertRaises(chain.RelayError):
            self.controller.relay()
        self.assertFalse(self.api.posts)

    def test_relay_parent_is_verified_not_just_printed(self):
        self.env['GITHUB_EVENT_NAME'] = 'workflow_dispatch'
        self.env['RELAY_REQUEST_ID'] = 'r9a1'
        self.api.rows[0].update(event='workflow_dispatch', display_title='Relay r9a1')
        self.api.rows.append(record(9, chain.RELAY, 'Relay seed 9'))
        self.api.rows[-1]['run_attempt'] = 2
        with self.assertRaises(chain.RelayError):
            self.controller.relay()
        self.assertFalse(self.api.posts)
        self.api.rows[-1]['run_attempt'] = 1
        self.controller.relay()
        self.assertEqual(len(self.api.posts), 2)

    def test_source_entry_rechecks_after_admission_and_before_prepare(self):
        import refresh_pages
        env = dict(self.env, CHAIN_REQUEST_ID='u10a1', GH_TOKEN='test-token', MODE='refresh', CWA_API_KEY='test-only')
        with patch.dict(os.environ, env, clear=True), \
             patch.object(chain.Controller, 'admit', side_effect=chain.Stopped('controller_not_active')), \
             patch.object(refresh_pages, 'prepare_due') as prepare, \
             patch.object(chain, 'summary'), patch('sys.stderr', new_callable=io.StringIO):
            self.assertEqual(refresh_pages.main(['prepare']), 1)
            prepare.assert_not_called()


class UnconfirmedDispatchTests(unittest.TestCase):
    """Relay 43835501368 (2026-11-16): POST created Pages 43835544201 one second later,
    but the created>= listing never showed it within the reconcile window."""
    setUp = ControllerTests.setUp
    sleep = ControllerTests.sleep

    def pages_posts(self):
        return [p for p in self.api.posts if chain.PUBLISH in p[0]]

    def relay_posts(self):
        return [p for p in self.api.posts if chain.RELAY in p[0]]

    def keys(self):
        return [k for k, _ in self.messages]

    def message(self, key):
        return next(v for k, v in self.messages if k == key)

    def test_incident_post_accepted_but_never_listed_relay_continues(self):
        self.api.hidden_ids = {101}
        self.controller.relay()
        self.assertEqual(len(self.pages_posts()), 1)   # Never resent.
        self.assertEqual(len(self.relay_posts()), 1)
        self.assertIn('POST accepted', self.message('update_unconfirmed'))
        self.assertNotIn('update_run', self.keys())
        self.assertIn('next_relay', self.keys())
        self.assertEqual(self.elapsed, 600)             # Reconcile stayed inside the window.

    def test_listing_appears_late_within_relay_round(self):
        self.api.hidden_reads = 4
        self.controller.relay()
        self.assertEqual(self.message('update_run'), 101)
        self.assertIn(('dispatch_confirmed_after_reads', 5), self.messages)
        self.assertNotIn('update_unconfirmed', self.keys())
        self.assertEqual(len(self.pages_posts()), 1)

    def test_post_failure_creates_nothing_and_relay_continues(self):
        self.api.failed_posts = {chain.PUBLISH}
        self.controller.relay()
        self.assertEqual(len(self.pages_posts()), 1)
        self.assertIn('POST result unknown', self.message('update_unconfirmed'))
        self.assertIn('next_relay', self.keys())

    def test_next_relay_unconfirmed_does_not_resend_and_still_fails_visibly(self):
        self.api.hidden_ids = {102, 103}   # Hand-off and the fallback seed both unconfirmed.
        with self.assertRaisesRegex(chain.Unconfirmed, 'dispatch_unconfirmed_no_resend'):
            self.controller.relay()
        self.assertEqual(len(self.relay_posts()), 2)   # One hand-off, one seed; nothing more.
        self.assertNotIn('relay_request_id', self.relay_posts()[1][1]['inputs'])
        self.assertIn(('fallback_seed', 'sent but not confirmed; no resend'), self.messages)
        self.assertEqual(self.fallback_warnings, [])
        self.assertIn('pending behind the weather-relay lock', self.message('next_relay_unconfirmed'))
        self.assertEqual(self.message('next_request'), 'r10a1')
        self.assertEqual(self.message('update_run'), 101)
        self.assertLessEqual(self.elapsed, 600 + 2 * chain.RECONCILE_BUDGET)

    def test_next_relay_post_failure_is_reported_and_not_resent(self):
        self.api.failed_posts = {chain.RELAY}   # The seed POST fails too.
        with self.assertRaises(chain.Unconfirmed):
            self.controller.relay()
        self.assertEqual(len(self.relay_posts()), 2)
        self.assertIn('cron may be needed', self.message('next_relay_unconfirmed'))
        self.assertIn(('fallback_seed_response', 'api_transport_or_retry_exhausted; reconcile only, no resend'),
                      self.messages)

    def test_both_dispatches_unconfirmed_still_one_post_each(self):
        self.api.hidden_ids = {101, 102, 103}
        with self.assertRaises(chain.Unconfirmed):
            self.controller.relay()
        self.assertEqual((len(self.pages_posts()), len(self.relay_posts())), (1, 2))
        self.assertIn('update_unconfirmed', self.keys())

    # Hand-off fallback seed (Relay 47899084871 on 2026-12-07, 48556926964 on 2026-12-10).

    def test_incident_hand_off_created_but_never_started_seed_continues(self):
        self.api.stuck_ids = {102}          # Listed, queued, titled with the workflow name.
        self.controller.relay()              # Green: no exception.
        self.assertEqual(len(self.relay_posts()), 2)
        self.assertEqual(self.relay_posts()[1][1], {'ref': 'main', 'inputs': {}})
        self.assertIn('pending behind the weather-relay lock', self.message('next_relay_unconfirmed'))
        self.assertIn(('fallback_seed', '103:queued; the chain continues from this seed'), self.messages)
        self.assertEqual(len(self.fallback_warnings), 1)
        self.assertIn('Relay r10a1', self.fallback_warnings[0])
        self.assertEqual(self.warnings, [])
        self.assertLessEqual(self.elapsed, 600 + 2 * chain.RECONCILE_BUDGET + max(chain.RECONCILE_DELAYS))

    def test_incident_hand_off_transport_failure_seed_continues(self):
        self.api.post_failures = {chain.RELAY: 1}   # Hand-off POST fails; the seed POST works.
        self.controller.relay()
        self.assertEqual(len(self.relay_posts()), 2)
        self.assertIn('POST result unknown', self.message('next_relay_unconfirmed'))
        self.assertIn(('fallback_seed', '103:queued; the chain continues from this seed'), self.messages)
        self.assertEqual(len(self.fallback_warnings), 1)

    def test_cli_exits_zero_with_warning_when_seed_confirmed(self):
        self.api.stuck_ids = {102}
        with patch.dict(os.environ, dict(GITHUB_REPOSITORY='owner/repo'), clear=True), \
             patch.object(chain, 'GitHub', return_value=self.api), \
             patch.object(chain, 'Controller', side_effect=lambda api, env: self.controller), \
             patch.object(chain, 'summary'):
            self.assertEqual(chain.main(['relay']), 0)
        self.assertEqual(len(self.fallback_warnings), 1)

    def test_seed_confirmed_by_run_id_from_post(self):
        self.api.return_run_id = True
        self.api.stuck_ids = {102}
        self.api.hidden_ids = {103}         # Listing never shows the seed; its ID does.
        self.controller.relay()
        self.assertIn(('fallback_seed', '103:queued; the chain continues from this seed'), self.messages)

    def test_seed_id_with_wrong_identity_stops(self):
        self.api.return_run_id = True
        self.api.stuck_ids = {102}
        original = self.api.request
        def tampered(method, path, payload=None):
            result = original(method, path, payload)
            if path == '/actions/runs/103':
                result['head_branch'] = 'other'
            return result
        self.api.request = tampered
        with self.assertRaisesRegex(chain.RelayError, 'untrusted_dispatch_response'):
            self.controller.relay()
        self.assertEqual(len(self.relay_posts()), 2)

    def test_stuck_hand_off_alone_does_not_count_as_seed(self):
        self.api.stuck_ids = {102}
        self.api.hidden_ids = {103}
        with self.assertRaises(chain.Unconfirmed):
            self.controller.relay()
        self.assertEqual(len(self.relay_posts()), 2)
        self.assertEqual(self.fallback_warnings, [])

    def test_seed_listed_late_is_confirmed_within_budget(self):
        self.api.stuck_ids = {102}
        original = self.api.request
        reads = []
        def late(method, path, payload=None):
            result = original(method, path, payload)
            if len(self.relay_posts()) == 2 and '/runs?' in path and chain.RELAY in path:
                reads.append(path)
                if len(reads) < 4:
                    result['workflow_runs'] = [r for r in result['workflow_runs'] if r['id'] != 103]
                    result['total_count'] = len(result['workflow_runs'])
            return result
        self.api.request = late
        self.controller.relay()
        self.assertEqual(len(reads), 4)
        self.assertEqual(len(self.relay_posts()), 2)
        self.assertEqual(len(self.fallback_warnings), 1)

    def test_cron_or_manual_seed_arriving_meanwhile_also_counts(self):
        self.api.stuck_ids = {102}
        self.api.hidden_ids = {103}
        original = self.api.request
        def cron_meanwhile(method, path, payload=None):
            result = original(method, path, payload)
            if method == 'POST' and len(self.relay_posts()) == 2:   # Arrives after the seed POST.
                cron = record(150, chain.RELAY, chain.SEED_TITLE + '150', 'pending')
                cron['event'] = 'schedule'
                self.api.rows.append(cron)
            return result
        self.api.request = cron_meanwhile
        self.controller.relay()
        self.assertIn(('fallback_seed', '150:pending; the chain continues from this seed'), self.messages)

    def test_other_hand_offs_and_branches_do_not_count_as_seed(self):
        self.api.stuck_ids = {102}
        self.api.hidden_ids = {103}
        original = self.api.request
        def others_meanwhile(method, path, payload=None):
            result = original(method, path, payload)
            if method == 'POST' and len(self.relay_posts()) == 2:
                other = record(150, chain.RELAY, 'Relay r99a1', 'pending')
                branch = record(151, chain.RELAY, chain.SEED_TITLE + '151', 'pending')
                branch['head_branch'] = 'feature'
                push = record(152, chain.RELAY, chain.SEED_TITLE + '152', 'pending')
                push['event'] = 'push'
                self.api.rows += [other, branch, push]
            return result
        self.api.request = others_meanwhile
        with self.assertRaises(chain.Unconfirmed):
            self.controller.relay()

    def test_disabled_before_seed_stops_without_seed_post(self):
        self.api.stuck_ids = {102}
        after = []
        original = self.api.request
        def disable_after_hand_off(method, path, payload=None):
            if 'next_relay_unconfirmed' in self.keys():
                after.append(path)
                if path == '/actions/workflows/' + chain.RELAY:
                    self.api.active = False      # Disabled after the hand-off gave up.
            return original(method, path, payload)
        self.api.request = disable_after_hand_off
        with self.assertRaisesRegex(chain.Stopped, 'controller_not_active'):
            self.controller.relay()
        self.assertEqual(len(self.relay_posts()), 1)
        self.assertEqual(after, ['/actions/workflows/' + chain.RELAY])   # Checked before any read.
        self.assertNotIn('fallback_seed', self.keys())

    def test_disabled_between_seed_listing_and_post_sends_nothing(self):
        self.api.stuck_ids = {102}
        original = self.api.request
        def disable_after_listing(method, path, payload=None):
            result = original(method, path, payload)
            if 'next_relay_unconfirmed' in self.keys() and '/runs?' in path and chain.RELAY in path:
                self.api.active = False
            return result
        self.api.request = disable_after_listing
        with self.assertRaisesRegex(chain.Stopped, 'controller_not_active'):
            self.controller.relay()
        self.assertEqual(len(self.relay_posts()), 1)

    def test_seed_listing_failure_before_post_sends_nothing(self):
        self.api.stuck_ids = {102}
        original = self.api.request
        def flaky(method, path, payload=None):
            if len(self.relay_posts()) == 1 and '/runs?' in path and chain.RELAY in path:
                raise chain.RelayError('api_transport_or_retry_exhausted')
            return original(method, path, payload)
        self.api.request = flaky
        with self.assertRaises(chain.Unconfirmed):
            self.controller.relay()
        self.assertEqual(len(self.relay_posts()), 1)
        self.assertIn('not sent; relay listing unavailable', self.message('fallback_seed'))

    def test_seed_post_rejected_is_not_resent(self):
        self.api.stuck_ids = {102}
        original = self.api.request
        def reject_seed(method, path, payload=None):
            if method == 'POST' and chain.RELAY in path and len(self.relay_posts()) == 1:
                self.api.posts.append((path, payload))
                raise chain.RelayError('api_http_422')
            return original(method, path, payload)
        self.api.request = reject_seed
        with self.assertRaises(chain.Unconfirmed):
            self.controller.relay()
        self.assertEqual(len(self.relay_posts()), 2)
        self.assertIn('rejected (api_http_422)', self.message('fallback_seed'))

    def test_seed_relay_runs_as_a_normal_seed(self):
        self.api.stuck_ids = {102}
        self.controller.relay()
        self.env.update(GITHUB_RUN_ID='103', GITHUB_EVENT_NAME='workflow_dispatch', RELAY_REQUEST_ID='')
        next(r for r in self.api.rows if r['id'] == 103)['status'] = 'in_progress'
        self.messages.clear()
        self.elapsed = 0
        self.controller.relay()
        self.assertIn(('relay_parent_request', 'cron/manual seed'), self.messages)
        self.assertIn('next_relay', self.keys())

    def test_stuck_seed_is_not_confirmed_and_stays_red(self):
        self.api.stuck_ids = {102, 103}      # The seed never starts either (title never evaluated).
        with self.assertRaises(chain.Unconfirmed):
            self.controller.relay()
        self.assertEqual(len(self.relay_posts()), 2)
        self.assertEqual(self.fallback_warnings, [])

    def test_hand_off_missed_by_pre_post_listing_is_not_taken_for_the_seed(self):
        # Review P1: the stuck hand-off appears only after the pre-POST listing, the seed
        # POST creates nothing. Its title is the workflow name, so it must not count.
        self.api.stuck_ids = {102}
        self.api.post_failures = {chain.RELAY: 0}
        original = self.api.request
        state = {'listed': 0}
        def late_hand_off(method, path, payload=None):
            if method == 'POST' and len(self.relay_posts()) == 1:
                self.api.posts.append((path, payload))
                raise chain.RelayError('api_transport_or_retry_exhausted')   # Seed: nothing created.
            result = original(method, path, payload)
            if 'next_relay_unconfirmed' in self.keys() and '/runs?' in path and chain.RELAY in path:
                state['listed'] += 1
                if state['listed'] == 1:     # The pre-POST listing misses run 102.
                    result['workflow_runs'] = [r for r in result['workflow_runs'] if r['id'] != 102]
                    result['total_count'] = len(result['workflow_runs'])
            return result
        self.api.request = late_hand_off
        with self.assertRaises(chain.Unconfirmed):
            self.controller.relay()
        self.assertEqual(self.fallback_warnings, [])
        self.assertIn(('fallback_seed', 'sent but not confirmed; no resend'), self.messages)

    def test_seed_run_id_equal_to_existing_run_is_ignored(self):
        self.api.stuck_ids = {102}
        self.api.hidden_ids = {103}
        original = self.api.request
        def stale_id(method, path, payload=None):
            result = original(method, path, payload)
            if method == 'POST' and len(self.relay_posts()) == 2:
                return {'workflow_run_id': 102}          # An ID that already existed.
            return result
        self.api.request = stale_id
        with self.assertRaises(chain.Unconfirmed):
            self.controller.relay()
        self.assertNotIn('/actions/runs/102', [p for m, p in self.api.calls][-20:])

    def test_seed_id_identity_checks(self):
        for field, value in (('event', 'push'), ('id', 999), ('created_at', '2020-01-01T00:00:00+00:00'),
                             ('display_title', 'Relay r99a1')):
            with self.subTest(field=field):
                self.setUp()
                self.api.return_run_id = True
                self.api.stuck_ids = {102}
                original = self.api.request
                def tampered(method, path, payload=None, field=field, value=value, original=original):
                    result = original(method, path, payload)
                    if path == '/actions/runs/103':
                        result[field] = value
                    return result
                self.api.request = tampered
                with self.assertRaisesRegex(chain.RelayError, 'untrusted_dispatch_response'):
                    self.controller.relay()
                self.assertEqual(len(self.relay_posts()), 2)

    def test_seed_id_404_then_listed(self):
        self.api.return_run_id = True
        self.api.stuck_ids = {102}
        original = self.api.request
        def missing_by_id(method, path, payload=None):
            if path == '/actions/runs/103':
                raise chain.RelayError('api_http_404')
            return original(method, path, payload)
        self.api.request = missing_by_id
        self.controller.relay()
        self.assertIn(('fallback_seed', '103:queued; the chain continues from this seed'), self.messages)

    def test_seed_id_transient_read_falls_back_to_listing(self):
        self.api.return_run_id = True
        self.api.stuck_ids = {102}
        original = self.api.request
        def flaky_by_id(method, path, payload=None):
            if path == '/actions/runs/103':
                raise chain.RelayError('api_transport_or_retry_exhausted')
            return original(method, path, payload)
        self.api.request = flaky_by_id
        self.controller.relay()
        self.assertIn(('fallback_seed', '103:queued; the chain continues from this seed'), self.messages)

    def test_seed_id_title_not_evaluated_keeps_reading(self):
        self.api.return_run_id = True
        self.api.stuck_ids = {102}
        self.api.hidden_ids = {103}
        original = self.api.request
        reads = []
        def untitled(method, path, payload=None):
            result = original(method, path, payload)
            if path == '/actions/runs/103':
                reads.append(path)
                if len(reads) < 3:
                    result['display_title'] = chain.RELAY_NAME
            return result
        self.api.request = untitled
        self.controller.relay()
        self.assertEqual(len(reads), 3)
        self.assertEqual(len(self.fallback_warnings), 1)

    def test_seed_post_rejected_does_not_reconcile(self):
        self.api.stuck_ids = {102}
        original = self.api.request
        after = []
        def reject_seed(method, path, payload=None):
            if len(self.relay_posts()) == 2:
                after.append(path)
            if method == 'POST' and chain.RELAY in path and len(self.relay_posts()) == 1:
                self.api.posts.append((path, payload))
                raise chain.RelayError('api_http_403')
            return original(method, path, payload)
        self.api.request = reject_seed
        with self.assertRaises(chain.Unconfirmed):
            self.controller.relay()
        self.assertEqual(after, [])
        self.assertEqual(self.elapsed, 600 + sum(chain.RECONCILE_DELAYS))   # Only the hand-off reconcile slept.

    def test_disabled_during_seed_reconcile_stops(self):
        self.api.stuck_ids = {102}
        self.api.hidden_ids = {103}
        original = self.api.request
        def disable_later(method, path, payload=None):
            if len(self.relay_posts()) == 2 and path == '/actions/workflows/' + chain.RELAY:
                self.api.active = False
            return original(method, path, payload)
        self.api.request = disable_later
        with self.assertRaisesRegex(chain.Stopped, 'controller_not_active'):
            self.controller.relay()
        self.assertEqual(len(self.relay_posts()), 2)

    def test_transient_listing_during_seed_reconcile_is_a_miss(self):
        self.api.stuck_ids = {102}
        original = self.api.request
        failures = []
        def flaky(method, path, payload=None):
            if len(self.relay_posts()) == 2 and '/runs?' in path and chain.RELAY in path and len(failures) < 2:
                failures.append(path)
                raise chain.RelayError('incomplete_run_query')
            return original(method, path, payload)
        self.api.request = flaky
        self.controller.relay()
        self.assertEqual(len(failures), 2)
        self.assertEqual(len(self.fallback_warnings), 1)

    def test_seed_reconcile_budget_bounds_slow_reads(self):
        self.api.stuck_ids = {102}
        self.api.hidden_ids = {103}
        original = self.controller.seed_runs
        reads = []
        def slow(*args):
            self.elapsed += 30
            reads.append(args)
            return original(*args)
        self.controller.seed_runs = slow
        start = []
        original_fallback = self.controller.fallback_seed
        def timed(since):
            start.append(self.elapsed)
            return original_fallback(since)
        self.controller.fallback_seed = timed
        with self.assertRaises(chain.Unconfirmed):
            self.controller.relay()
        self.assertLess(len(reads), len(chain.RECONCILE_DELAYS) + 1)
        self.assertLessEqual(self.elapsed - start[0], chain.RECONCILE_BUDGET + 30 + max(chain.RECONCILE_DELAYS))

    def test_fallback_warning_annotation_format(self):
        with patch('builtins.print') as output:
            chain.fallback_warning('a%b\nc')
        output.assert_called_once_with('::warning title=Relay hand-off fallback::a%25b%0Ac', flush=True)

    def test_relay_name_matches_workflow(self):
        workflow = (Path(__file__).resolve().parents[2] / '.github/workflows' / chain.RELAY).read_text(encoding='utf-8')
        self.assertIn('\nname: ' + chain.RELAY_NAME + '\n', '\n' + workflow)
        self.assertIn("format('Relay seed {0}', github.run_id)", workflow)
        self.assertEqual(chain.SEED_TITLE, 'Relay seed ')

    def test_cli_exit_codes_for_unconfirmed_dispatches(self):
        self.api.hidden_ids = {101}
        with patch.dict(os.environ, dict(GITHUB_REPOSITORY='owner/repo'), clear=True), \
             patch.object(chain, 'GitHub', return_value=self.api), \
             patch.object(chain, 'Controller', side_effect=lambda api, env: self.controller), \
             patch.object(chain, 'summary'):
            self.assertEqual(chain.main(['relay']), 0)  # Pages unconfirmed: relay handed off.
        self.assertIn('next_relay', self.keys())
        self.setUp()
        self.api.hidden_ids = {102, 103}
        with patch.dict(os.environ, dict(GITHUB_REPOSITORY='owner/repo'), clear=True), \
             patch.object(chain, 'GitHub', return_value=self.api), \
             patch.object(chain, 'Controller', side_effect=lambda api, env: self.controller), \
             patch.object(chain, 'summary') as output:
            self.assertEqual(chain.main(['relay']), 1)  # Next relay unconfirmed: stays red.
        output.assert_any_call('safe_stop', 'dispatch_unconfirmed_no_resend')

    def next_round(self):
        """Continue with the relay run that round one dispatched (ID 102)."""
        self.api.hidden_ids = set()
        self.env.update(GITHUB_RUN_ID='102', GITHUB_EVENT_NAME='workflow_dispatch', RELAY_REQUEST_ID='r10a1')
        self.messages.clear()
        self.elapsed = 0

    def test_next_round_is_blocked_by_busy_unconfirmed_run(self):
        self.api.hidden_ids = {101}
        self.controller.relay()
        self.next_round()
        # In the incident the publisher was still queued/building ten minutes later.
        for status in ('queued', 'in_progress', 'pending', 'waiting'):
            with self.subTest(status=status):
                next(r for r in self.api.rows if r['id'] == 101)['status'] = status
                before = len(self.pages_posts())
                self.controller.relay()
                self.assertEqual(len(self.pages_posts()), before)
                self.assertIn('busy', self.keys())
                self.api.rows = [r for r in self.api.rows if r['id'] <= 102]
                self.api.posts = self.api.posts[:2]
                self.messages.clear()
                self.elapsed = 0

    def test_next_round_waits_cadence_after_finished_unconfirmed_run(self):
        self.api.hidden_ids = {101}
        self.controller.relay()
        self.next_round()
        finished = next(r for r in self.api.rows if r['id'] == 101)
        finished.update(status='completed', created_at='2026-11-05T23:59:00+00:00')
        posted_at = []
        original = self.api.request
        def track(method, path, payload=None):
            if path.endswith(chain.PUBLISH + '/dispatches'):
                posted_at.append(self.elapsed)
            return original(method, path, payload)
        self.api.request = track
        self.controller.relay()
        self.assertIn(('cadence_wait_seconds', 540.0), self.messages)
        self.assertEqual(posted_at, [540])          # Not before 600 s after the unconfirmed run.
        self.assertEqual(self.pages_posts()[-1][1]['inputs']['chain_request_id'], 'u102a1')

    def test_unconfirmed_run_that_appears_twice_is_rejected_by_admission(self):
        self.api.hidden_ids = {101}
        self.controller.relay()
        # If a second run with the same identity ever existed, the later one is skipped.
        self.api.rows.append(record(150, chain.PUBLISH, 'Pages chain u10a1', 'in_progress'))
        self.env.update(GITHUB_RUN_ID='150', GITHUB_EVENT_NAME='workflow_dispatch',
                        CHAIN_REQUEST_ID='u10a1', SOURCE_MODE='auto', MODE='refresh', RETENTION_DAYS='15')
        self.api.hidden_ids = set()
        with self.assertRaisesRegex(chain.Stopped, 'duplicate_chain_request'):
            self.controller.admit()

    def test_run_id_from_post_confirms_without_listing(self):
        self.api.return_run_id = True
        self.api.hidden_ids = {101}
        found = self.controller.dispatch(chain.PUBLISH, dict(chain_request_id='u10a1'), 'Pages chain u10a1', NOW)
        self.assertEqual(found['id'], 101)
        self.assertEqual(self.elapsed, 0)
        self.assertIn(('dispatch_confirmed_by_id', 101), self.messages)
        self.assertEqual(len(self.api.posts), 1)

    def test_run_id_404_then_readable(self):
        self.api.return_run_id = True
        self.api.hidden_ids = {101}
        self.api.id_404_reads = 2
        found = self.controller.dispatch(chain.PUBLISH, dict(chain_request_id='u10a1'), 'Pages chain u10a1', NOW)
        self.assertEqual(found['id'], 101)
        self.assertEqual(self.elapsed, sum(chain.RECONCILE_DELAYS[:2]))
        self.assertEqual(len(self.api.posts), 1)

    def test_run_id_title_not_yet_evaluated_falls_back_to_listing(self):
        self.api.return_run_id = True
        original = self.api.request
        def untitled(method, path, payload=None):
            result = original(method, path, payload)
            if path == '/actions/runs/101':
                result['display_title'] = 'Publish validated snapshot to Pages'
            return result
        self.api.request = untitled
        found = self.controller.dispatch(chain.PUBLISH, dict(chain_request_id='u10a1'), 'Pages chain u10a1', NOW)
        self.assertEqual(found['id'], 101)
        self.assertNotIn('dispatch_confirmed_by_id', self.keys())

    def test_run_id_with_wrong_identity_stops_without_resend(self):
        self.api.return_run_id = True
        for field, value in (('head_branch', 'other'), ('event', 'push'), ('id', 999),
                             ('created_at', '2020-01-01T00:00:00+00:00')):
            with self.subTest(field=field):
                self.setUp()
                self.api.return_run_id = True
                original = self.api.request
                def tampered(method, path, payload=None, field=field, value=value, original=original):
                    result = original(method, path, payload)
                    if path == '/actions/runs/101':
                        result[field] = value
                    return result
                self.api.request = tampered
                with self.assertRaisesRegex(chain.RelayError, 'untrusted_dispatch_response'):
                    self.controller.relay()
                self.assertEqual(len(self.api.posts), 1)

    def test_run_id_and_listing_disagree_is_ambiguous(self):
        self.api.return_run_id = True
        original = self.api.request
        def other(method, path, payload=None):
            result = original(method, path, payload)
            if path == '/actions/runs/101':
                result['display_title'] = 'not yet evaluated'
            if '/runs?' in path and 'created=' in path:
                for row in result['workflow_runs']:
                    if row['id'] == 101:
                        row['id'] = 103
            return result
        self.api.request = other
        with self.assertRaisesRegex(chain.RelayError, 'ambiguous_dispatch_identity'):
            self.controller.dispatch(chain.PUBLISH, dict(chain_request_id='u10a1'), 'Pages chain u10a1', NOW)
        self.assertEqual(len(self.api.posts), 1)

    def test_untrusted_listing_match_after_post_still_stops_relay(self):
        original = self.api.request
        def wrong(method, path, payload=None):
            result = original(method, path, payload)
            if '/runs?' in path and 'created=' in path:
                for row in result['workflow_runs']:
                    if row['id'] == 101:
                        row['head_branch'] = 'other'
            return result
        self.api.request = wrong
        with self.assertRaisesRegex(chain.RelayError, 'untrusted_matching_run'):
            self.controller.relay()
        self.assertEqual(len(self.api.posts), 1)       # No hand-off on integrity failure.

    def test_transient_listing_failure_after_post_is_a_miss_not_a_stop(self):
        original = self.api.request
        failures = []
        def flaky(method, path, payload=None):
            if self.api.posts and '/runs?' in path and 'created=' in path and len(failures) < 2:
                failures.append(path)
                raise chain.RelayError('api_transport_or_retry_exhausted')
            return original(method, path, payload)
        self.api.request = flaky
        self.controller.relay()
        self.assertEqual(self.message('update_run'), 101)
        self.assertEqual(len(self.pages_posts()), 1)
        self.assertIn('next_relay', self.keys())

    def test_reconcile_budget_bounds_slow_reads(self):
        self.api.hidden_ids = {101}
        original = self.controller.matching
        reads = []
        def slow(*args):
            self.elapsed += 30          # Each listing burns 30 s in GET retries.
            reads.append(args)
            return original(*args)
        self.controller.matching = slow
        with self.assertRaises(chain.Unconfirmed):
            self.controller.dispatch(chain.PUBLISH, dict(chain_request_id='u10a1'), 'Pages chain u10a1', NOW)
        self.assertLess(len(reads) - 1, len(chain.RECONCILE_DELAYS) + 1)  # First read is the pre-POST check.
        self.assertLessEqual(self.elapsed, 30 + chain.RECONCILE_BUDGET + 30 + max(chain.RECONCILE_DELAYS))

    def test_explicit_post_rejection_fails_visibly_without_reconcile_or_resend(self):
        original = self.api.request
        def reject(method, path, payload=None):
            if method == 'POST':
                self.api.posts.append((path, payload))
                raise chain.RelayError('api_http_422')
            return original(method, path, payload)
        self.api.request = reject
        with self.assertRaisesRegex(chain.RelayError, 'dispatch_rejected_422'):
            self.controller.relay()
        self.assertEqual(len(self.api.posts), 1)
        self.assertEqual(self.elapsed, 0)
        self.assertNotIn('update_unconfirmed', self.keys())

    def test_oversized_listing_after_post_is_not_a_transient_miss(self):
        original = self.api.request
        def flood(method, path, payload=None):
            result = original(method, path, payload)
            if self.api.posts and '/runs?' in path and 'created=' in path:
                result['total_count'] = 101
            return result
        self.api.request = flood
        with self.assertRaisesRegex(chain.TooManyRuns, 'incomplete_run_query'):
            self.controller.relay()
        self.assertEqual(len(self.api.posts), 1)
        self.assertNotIn('update_unconfirmed', self.keys())

    def test_child_observation_read_failure_still_hands_off(self):
        original = self.api.request
        def flaky(method, path, payload=None):
            if path == '/actions/runs/101' and self.elapsed >= 600:
                raise chain.RelayError('api_transport_or_retry_exhausted')
            return original(method, path, payload)
        self.api.request = flaky
        self.controller.relay()
        self.assertIn('not observed', self.message('update_observed_result'))
        self.assertIn('next_relay', self.keys())

    def test_child_observation_integrity_failure_still_stops(self):
        original = self.api.request
        def bad(method, path, payload=None):
            if path == '/actions/runs/101' and self.elapsed >= 600:
                raise chain.RelayError('api_http_403')
            return original(method, path, payload)
        self.api.request = bad
        with self.assertRaisesRegex(chain.RelayError, 'api_http_403'):
            self.controller.relay()
        self.assertEqual(len(self.relay_posts()), 0)


class TransientPublisherStateTests(unittest.TestCase):
    """Relay 44631504533 (2026-11-19 22:45Z): the first busy listing kept reporting a
    total_count that disagreed with its rows, the relay stopped with
    incomplete_run_query and nothing ran until the 01:15Z cron seed (~2.5 h)."""
    setUp = ControllerTests.setUp
    sleep = ControllerTests.sleep
    pages_posts = UnconfirmedDispatchTests.pages_posts
    relay_posts = UnconfirmedDispatchTests.relay_posts
    keys = UnconfirmedDispatchTests.keys

    def next_round(self):
        # A skipped round's only POST is the hand-off, so the next relay is run 101.
        self.assertEqual(next(r for r in self.api.rows if r['id'] == 101)['display_title'], 'Relay r10a1')
        self.env.update(GITHUB_RUN_ID='101', GITHUB_EVENT_NAME='workflow_dispatch', RELAY_REQUEST_ID='r10a1')
        self.messages.clear()
        self.elapsed = 0

    STATUS = 'status='
    RECENT = 'created=%3E%3D2026-11-05T23%3A50'   # relay() recent listing (now - 600 s)
    MATCH = 'created=%3E%3D2026-11-06T00%3A00'    # dispatch() duplicate check (since run start)

    def fail(self, marker, kind='inconsistent', workflow=chain.PUBLISH, reads=None, after=0):
        """Break listings of `workflow` whose query contains `marker`.

        reads: how many matching reads fail (None = all); after: only from this elapsed time."""
        original = self.api.request
        state = dict(left=reads, seen=[])
        def broken(method, path, payload=None):
            listing = path.startswith('/actions/workflows/' + workflow + '/runs?') and marker in path
            if not listing or self.elapsed < after or state['left'] == 0:
                return original(method, path, payload)
            if state['left'] is not None:
                state['left'] -= 1
            state['seen'].append(self.elapsed)
            if kind == 'transport':
                raise chain.RelayError('api_transport_or_retry_exhausted')
            if kind == 'forbidden':
                raise chain.RelayError('api_http_403')
            result = original(method, path, payload)
            if kind == 'inconsistent':
                result['total_count'] += 1
            elif kind == 'overflow':
                result['total_count'] = 101
            elif kind == 'invalid':
                result['workflow_runs'] = result['workflow_runs'] + [dict(id='bad')]
                result['total_count'] = len(result['workflow_runs'])
            return result
        self.api.request = broken
        return state['seen']

    def with_recent_auto_run(self):
        self.api.rows.append(record(79, chain.PUBLISH, 'Pages chain u9a1'))
        self.api.rows[-1]['created_at'] = '2026-11-05T23:55:00+00:00'

    def assert_skipped_and_handed_off(self, error='incomplete_run_query'):
        self.assertEqual(self.pages_posts(), [])
        self.assertEqual(len(self.relay_posts()), 1)
        self.assertEqual(self.relay_posts()[0][1]['inputs'], {'relay_request_id': 'r10a1'})
        updates = [v for k, v in self.messages if k == 'update']
        self.assertEqual(len(updates), 1)
        self.assertIn('publisher state unknown (' + error + ')', updates[0])
        self.assertNotIn('update_run', self.keys())
        self.assertNotIn('update_unconfirmed', self.keys())
        self.assertIn('next_relay', self.keys())
        self.assertEqual(self.elapsed, 600)          # Normal cadence, no early hand-off.
        self.assertEqual(len(self.warnings), 1)      # One yellow annotation per skipped round.
        self.assertIn('Publisher state unknown (' + error + ')', self.warnings[0])

    def test_incident_inconsistent_busy_listing_on_every_attempt(self):
        # Exactly the incident: all three reads of the first busy listing disagree.
        seen = self.fail(self.STATUS, reads=len(chain.LISTING_RETRY_DELAYS) + 1)
        self.controller.relay()
        self.assertEqual(seen, [0, 2, 6])            # Bounded re-reads still happen first.
        self.assert_skipped_and_handed_off()
        listing_calls = [p for m, p in self.api.calls if chain.PUBLISH + '/runs?' in p]
        self.assertEqual(len(listing_calls), 3)      # No recent listing, no Pages preflight.

    def test_incident_cli_exits_zero_and_hands_off(self):
        self.fail(self.STATUS, reads=3)
        with patch.dict(os.environ, dict(GITHUB_REPOSITORY='owner/repo'), clear=True), \
             patch.object(chain, 'GitHub', return_value=self.api), \
             patch.object(chain, 'Controller', side_effect=lambda api, env: self.controller), \
             patch.object(chain, 'summary') as output:
            self.assertEqual(chain.main(['relay']), 0)
        self.assertNotIn('safe_stop', [c.args[0] for c in output.call_args_list])
        self.assert_skipped_and_handed_off()

    def test_transport_failure_on_later_busy_status_is_skipped(self):
        original = self.api.request
        def flaky(method, path, payload=None):
            if 'status=pending' in path:
                raise chain.RelayError('api_transport_or_retry_exhausted')
            return original(method, path, payload)
        self.api.request = flaky
        self.api.rows.append(record(77, chain.PUBLISH, status='queued'))  # Seen before the failure.
        self.controller.relay()
        self.assert_skipped_and_handed_off('api_transport_or_retry_exhausted')
        self.assertNotIn('busy', self.keys())        # Partial busy results are not reported as complete.

    def test_recent_listing_transient_is_skipped(self):
        self.fail(self.RECENT)
        self.controller.relay()
        self.assert_skipped_and_handed_off()

    def test_post_cadence_recheck_transient_is_skipped(self):
        self.with_recent_auto_run()
        self.fail(self.STATUS, kind='transport', after=1)   # Only after the 300 s wait began.
        self.controller.relay()
        self.assertIn(('cadence_wait_seconds', 300.0), self.messages)
        self.assert_skipped_and_handed_off('api_transport_or_retry_exhausted')

    def test_post_cadence_recheck_inconsistent_on_every_attempt_is_skipped(self):
        self.with_recent_auto_run()
        seen = self.fail(self.STATUS, after=1, reads=3)
        self.controller.relay()
        self.assertEqual(seen, [300, 302, 306])
        self.assert_skipped_and_handed_off()

    def test_dispatch_duplicate_check_transient_is_skipped(self):
        self.fail(self.MATCH, workflow=chain.PUBLISH)
        self.controller.relay()
        self.assert_skipped_and_handed_off()

    def test_dispatch_busy_preflight_transient_is_skipped(self):
        # First busy check passes; the dispatch preflight busy read (2nd round of status reads) fails.
        reads = []
        original = self.api.request
        def flaky(method, path, payload=None):
            if chain.PUBLISH + '/runs?' in path and self.STATUS in path:
                reads.append(path)
                if len(reads) > len(chain.ACTIVE):
                    raise chain.RelayError('api_transport_or_retry_exhausted')
            return original(method, path, payload)
        self.api.request = flaky
        self.controller.relay()
        self.assertEqual(len(reads), len(chain.ACTIVE) + 1)
        self.assert_skipped_and_handed_off('api_transport_or_retry_exhausted')

    def test_state_unknown_is_raised_only_before_pages_post(self):
        self.fail(self.MATCH, kind='transport', workflow=chain.PUBLISH)
        with self.assertRaisesRegex(chain.StateUnknown, 'api_transport_or_retry_exhausted'):
            self.controller.dispatch(chain.PUBLISH, {}, 'Pages chain u10a1', NOW)
        self.assertFalse(self.api.posts)

    def test_reads_after_pages_post_keep_existing_behaviour(self):
        # Transient listing misses after the POST are reconcile misses, not "state unknown".
        self.api.hidden_ids = {101}
        self.controller.relay()
        self.assertEqual(len(self.pages_posts()), 1)
        self.assertIn('update_unconfirmed', self.keys())
        self.assertNotIn('publisher state unknown', str(self.messages))

    def test_hand_off_preflight_transient_still_stops_visibly(self):
        # Not widened: the hand-off keeps its existing stop on a failed duplicate check.
        self.fail(self.MATCH, workflow=chain.RELAY)
        with self.assertRaises(chain.RelayError) as caught:
            self.controller.relay()
        self.assertNotIsInstance(caught.exception, chain.StateUnknown)
        self.assertEqual(str(caught.exception), 'incomplete_run_query')
        self.assertEqual(len(self.pages_posts()), 1)
        self.assertEqual(self.relay_posts(), [])

    def test_too_many_runs_still_stops_everywhere(self):
        for marker, after in ((self.STATUS, 0), (self.RECENT, 0), (self.MATCH, 0), (self.STATUS, 1)):
            with self.subTest(marker=marker, after=after):
                self.setUp()
                if after:
                    self.with_recent_auto_run()
                self.fail(marker, kind='overflow', after=after)
                with self.assertRaises(chain.TooManyRuns):
                    self.controller.relay()
                self.assertFalse(self.api.posts)
                self.assertNotIn('next_relay', self.keys())
                self.assertNotIn('publisher state unknown', str(self.messages))
                self.assertEqual(self.warnings, [])

    def test_non_transient_errors_still_stop_everywhere(self):
        for kind, error in (('forbidden', 'api_http_403'), ('invalid', 'invalid_run_record')):
            for marker, after in ((self.STATUS, 0), (self.RECENT, 0), (self.MATCH, 0), (self.STATUS, 1)):
                with self.subTest(kind=kind, marker=marker, after=after):
                    self.setUp()
                    if after:
                        self.with_recent_auto_run()
                    self.fail(marker, kind=kind, after=after)
                    with self.assertRaisesRegex(chain.RelayError, error):
                        self.controller.relay()
                    self.assertFalse(self.api.posts)
                    self.assertNotIn('publisher state unknown', str(self.messages))
                    self.assertEqual(self.warnings, [])

    def test_controller_switch_read_failure_still_fails_closed(self):
        self.fail(self.STATUS, reads=3)
        original = self.api.request
        def switch(method, path, payload=None):
            if path == '/actions/workflows/' + chain.RELAY and self.elapsed >= 300:
                raise chain.RelayError('api_transport_or_retry_exhausted')
            return original(method, path, payload)
        self.api.request = switch
        with self.assertRaisesRegex(chain.RelayError, 'api_transport_or_retry_exhausted'):
            self.controller.relay()
        self.assertFalse(self.api.posts)

    def test_disable_during_skipped_round_still_stops(self):
        self.fail(self.STATUS, reads=3)
        def stop(seconds):
            self.sleep(seconds)
            if self.elapsed >= 100:
                self.api.active = False
        self.controller.sleep = stop
        with self.assertRaises(chain.Stopped):
            self.controller.relay()
        self.assertFalse(self.api.posts)

    def test_next_relay_recovers_with_one_normal_update(self):
        self.fail(self.STATUS, reads=3)
        self.controller.relay()
        self.assert_skipped_and_handed_off()
        self.next_round()
        self.controller.relay()
        self.assertEqual(len(self.pages_posts()), 1)   # One update, no catch-up burst.
        self.assertEqual(self.pages_posts()[0][1]['inputs']['chain_request_id'], 'u101a1')
        self.assertEqual(len(self.relay_posts()), 2)
        self.assertEqual(self.relay_posts()[1][1]['inputs'], {'relay_request_id': 'r101a1'})
        self.assertNotIn('cadence_wait_seconds', self.keys())  # Nothing was dispatched last round.
        self.assertNotIn('publisher state unknown', str(self.messages))
        self.assertEqual(len(self.warnings), 1)                # Only the skipped round warned.
        self.assertEqual(self.elapsed, 600)

    def test_normal_busy_and_unconfirmed_rounds_do_not_warn(self):
        for setup in (lambda: None,
                      lambda: self.api.rows.append(record(77, chain.PUBLISH, status='queued')),
                      lambda: self.api.hidden_ids.add(101)):
            with self.subTest(setup=setup):
                self.setUp()
                setup()
                self.controller.relay()
                self.assertEqual(self.warnings, [])
                self.assertIn('next_relay', self.keys())

    def test_warning_annotation_format_is_escaped(self):
        with patch('builtins.print') as output:
            chain.warning('state unknown (incomplete_run_query)\n100% skipped\r')
        output.assert_called_once_with('::warning title=Relay update skipped::state unknown '
                                       '(incomplete_run_query)%0A100%25 skipped%0D', flush=True)

    def test_default_controller_prints_warning_annotation(self):
        controller = chain.Controller(self.api, self.env, clock=lambda: self.elapsed, sleep=self.sleep,
                                      now=lambda: NOW, report=lambda k, v: None)
        self.controller = controller
        self.fail(self.STATUS, reads=3)
        with patch('builtins.print') as output:
            controller.relay()
        lines = [c.args[0] for c in output.call_args_list if str(c.args[0]).startswith('::warning')]
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith('::warning title=Relay update skipped::Publisher state unknown '
                                            '(incomplete_run_query); no Pages update dispatched'))
        self.assertNotIn('\n', lines[0])

    def test_next_relay_still_respects_busy_and_cadence_after_skip(self):
        self.fail(self.STATUS, reads=3)
        self.controller.relay()
        self.next_round()
        self.api.rows.append(record(90, chain.PUBLISH, 'manual', 'in_progress'))
        self.controller.relay()
        self.assertEqual(self.pages_posts(), [])
        self.assertIn('busy', self.keys())
        self.assertEqual(len(self.relay_posts()), 2)


class TransportTests(unittest.TestCase):
    def response(self, body=b'{}', status=200):
        response = Mock(status=status)
        response.read.return_value = body
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        return response

    def client(self, effects):
        opener, sleep = Mock(), Mock()
        opener.open.side_effect = effects
        return chain.GitHub('owner/repo', 'test-only-token', opener=opener, sleep=sleep), opener, sleep

    def test_get_retries_exactly_three_and_post_never_retries(self):
        for method, count in [('GET', 3), ('POST', 1)]:
            api, opener, sleep = self.client([URLError('offline')] * 3)
            with self.subTest(method=method), self.assertRaises(chain.RelayError):
                api.request(method, '/actions/workflows/x')
            self.assertEqual(opener.open.call_count, count)
            self.assertEqual(sleep.call_count, count - 1)

    def test_429_and_5xx_are_bounded_but_403_not_retried(self):
        for status, count in [(429, 3), (503, 3), (403, 1)]:
            errors = [HTTPError('https://api.github.com/', status, 'error', {}, None) for _ in range(3)]
            api, opener, _ = self.client(errors)
            with self.subTest(status=status), self.assertRaises(chain.RelayError):
                api.request('GET', '/actions/workflows/x')
            self.assertEqual(opener.open.call_count, count)

    def test_read_retry_can_recover_and_uses_fixed_api_origin(self):
        api, opener, sleep = self.client([URLError('offline'), self.response()])
        self.assertEqual(api.request('GET', '/actions/workflows/x'), {})
        self.assertEqual(sleep.call_count, 1)
        request = opener.open.call_args.args[0]
        self.assertTrue(request.full_url.startswith('https://api.github.com/repos/owner/repo/actions/'))
        self.assertEqual(opener.open.call_args.kwargs['timeout'], 10)

    def test_truncated_response_is_transport_failure_with_no_post_retry(self):
        for method, count in [('GET', 3), ('POST', 1)]:
            response = self.response()
            response.read.side_effect = IncompleteRead(b'partial', 100)
            api, opener, _ = self.client([response] * 3)
            with self.subTest(method=method), self.assertRaises(chain.RelayError):
                api.request(method, '/actions/workflows/x')
            self.assertEqual(opener.open.call_count, count)

    def test_oversized_corrupt_and_nonobject_responses_stop(self):
        for body in (b'x' * (chain.MAX_BODY + 1), b'invalid-json', b'[]'):
            api, opener, _ = self.client([self.response(body)])
            with self.assertRaises(chain.RelayError):
                api.request('GET', '/actions/workflows/x')
            self.assertEqual(opener.open.call_count, 1)

    def test_redirect_is_refused_without_forwarding_credentials(self):
        with self.assertRaises(chain.RelayError):
            chain.NoRedirect().redirect_request(None, None, 302, '', {}, 'https://other.invalid/')

    def test_manual_cli_and_output_write_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / 'output'
            env = dict(GITHUB_REPOSITORY='owner/repo', GITHUB_OUTPUT=str(output))
            with patch.dict(os.environ, env, clear=True), patch.object(chain, 'summary'), \
                 patch.object(chain.GitHub, 'request', side_effect=AssertionError('network forbidden')):
                self.assertEqual(chain.main(['admit']), 0)
                self.assertEqual(output.read_text(), 'allowed=true\n')
                os.environ['GITHUB_OUTPUT'] = folder
                self.assertEqual(chain.main(['admit']), 1)


if __name__ == '__main__':
    unittest.main()
