import os
import tempfile
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from ai_lab_chatbot.mycroft import health

from . import logs


def _logging(tmpdir):
    return {
        'version': 1,
        'handlers': {
            'console': {'class': 'logging.StreamHandler'},
            'file': {
                'class': 'logging.handlers.RotatingFileHandler',
                'filename': os.path.join(tmpdir, 'debug.log'),
                'backupCount': 2,
            },
        },
    }


SAMPLE = (
    "[2026-10-18 09:00:00] INFO django.server: GET / 200\n"
    "[2026-10-18 09:00:01] ERROR ai_lab_chatbot.views: Mycroft stream failed\n"
    "Traceback (most recent call last):\n"
    "httpcore.ConnectError: [Errno 111] Connection refused\n"
    "[2026-10-18 09:00:02] WARNING django.security.DisallowedHost: Invalid HTTP_HOST header: 'tossdown.com'\n"
    "[2026-10-18 09:00:03] DEBUG core.views: Parsed UPS data\n"
)


class LogHelperTests(SimpleTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, 'debug.log')
        override = override_settings(LOGGING=_logging(self.tmp.name))
        override.enable()
        self.addCleanup(override.disable)

    def test_only_file_handlers_listed(self):
        open(self.path, 'w').close()
        open(self.path + '.2', 'w').close()
        [log] = logs.available_logs()
        self.assertEqual(log['key'], 'file')
        self.assertEqual([b['index'] for b in log['backups']], [2])

    def test_resolve_log_whitelist(self):
        self.assertEqual(logs.resolve_log('file'), self.path)
        self.assertEqual(logs.resolve_log('file', 2), self.path + '.2')
        self.assertIsNone(logs.resolve_log('file', 3))
        self.assertIsNone(logs.resolve_log('file', -1))
        self.assertIsNone(logs.resolve_log('console'))
        self.assertIsNone(logs.resolve_log('../../etc/passwd'))

    def test_tail_lines_spans_blocks(self):
        with open(self.path, 'w', newline='\n') as f:
            for i in range(1000):
                f.write(f'line {i}\n')
        self.assertEqual(logs.tail_lines(self.path, 3, block_size=16), ['line 997', 'line 998', 'line 999'])
        self.assertEqual(len(logs.tail_lines(self.path, 5000)), 1000)

    def test_group_entries_keeps_traceback(self):
        entries = logs.group_entries(SAMPLE.splitlines())
        self.assertEqual(len(entries), 4)
        self.assertEqual(entries[1]['level'], 'ERROR')
        self.assertIn('Connection refused', entries[1]['message'])

    def test_group_entries_orphan_lines(self):
        entries = logs.group_entries(['  File "x.py", line 1', SAMPLE.splitlines()[0]])
        self.assertIsNone(entries[0]['level'])
        self.assertEqual(entries[1]['level'], 'INFO')

    def test_filter_entries(self):
        entries = logs.group_entries(SAMPLE.splitlines())
        self.assertEqual([e['level'] for e in logs.filter_entries(entries, 'WARNING')], ['ERROR', 'WARNING'])
        self.assertEqual(len(logs.filter_entries(entries, query='connection REFUSED')), 1)
        self.assertEqual(len(logs.filter_entries(entries, query='disallowedhost')), 1)


class LogViewTests(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        with open(os.path.join(self.tmp.name, 'debug.log'), 'w', newline='\n') as f:
            f.write(SAMPLE)
        override = override_settings(LOGGING=_logging(self.tmp.name))
        override.enable()
        self.addCleanup(override.disable)
        self.staff = User.objects.create_user('staff', password='pw', is_staff=True)
        self.user = User.objects.create_user('plain', password='pw')

    def test_non_staff_redirected(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse('logs')).status_code, 302)
        self.assertEqual(self.client.get(reverse('log_download')).status_code, 302)

    def test_staff_sees_entries(self):
        self.client.force_login(self.staff)
        resp = self.client.get(reverse('logs'), {'level': 'ERROR'})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.context['entries']), 1)
        self.assertContains(resp, 'Mycroft stream failed')

    def test_unknown_log_or_backup_404(self):
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(reverse('logs'), {'log': '../../etc/passwd'}).status_code, 404)
        self.assertEqual(self.client.get(reverse('logs'), {'backup': '99'}).status_code, 404)
        self.assertEqual(self.client.get(reverse('logs'), {'backup': 'x'}).status_code, 404)

    def test_missing_backup_shows_message(self):
        self.client.force_login(self.staff)
        resp = self.client.get(reverse('logs'), {'backup': '1'})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "doesn&#x27;t exist yet")

    def test_download(self):
        self.client.force_login(self.staff)
        resp = self.client.get(reverse('log_download'))
        self.assertEqual(resp.status_code, 200)
        self.assertIn('attachment', resp['Content-Disposition'])
        self.assertEqual(b''.join(resp.streaming_content).decode(), SAMPLE)
        resp.close()


CHECKS = [
    health.Check('docker', 'Docker engine', health.OK, 'active (running)',
                 target='docker', actions=('restart',)),
    health.Check('container', 'Ollama container (ollama)', health.ERROR,
                 'exited (exit code 128)', hint='Try Start.',
                 command='docker logs --tail 50 ollama',
                 target='container', actions=('start',)),
]


@patch('ai_lab_chatbot.mycroft.health.run_checks', return_value=CHECKS)
class LogsMycroftViewTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user('staff', password='pw', is_staff=True)
        self.user = User.objects.create_user('plain', password='pw')

    def test_non_staff_redirected(self, _):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse('logs_mycroft')).status_code, 302)
        resp = self.client.post(reverse('logs_mycroft_action'),
                                {'target': 'container', 'action': 'start'})
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp['Location'].startswith(reverse('login')))

    def test_staff_sees_each_service_and_its_controls(self, _):
        self.client.force_login(self.staff)
        resp = self.client.get(reverse('logs_mycroft'))
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.context['summary']['ok'])
        self.assertContains(resp, '1 problem')
        self.assertContains(resp, 'Ollama container (ollama)')
        self.assertContains(resp, 'docker logs --tail 50 ollama')
        self.assertContains(resp, 'name="action" value="start"')
        self.assertContains(resp, 'name="action" value="restart"')
        self.assertContains(resp, 'id="mycroft-health-initial"')
        self.assertContains(resp, 'NOPASSWD')

    def test_logs_page_links_to_tab(self, _):
        self.client.force_login(self.staff)
        self.assertContains(self.client.get(reverse('logs')), reverse('logs_mycroft'))

    def test_action_requires_post(self, _):
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(reverse('logs_mycroft_action')).status_code, 405)

    def test_action_rejects_unlisted(self, _):
        self.client.force_login(self.staff)
        for target, action in [('docker', 'stop'), ('nginx', 'restart'), ('container', 'rm')]:
            resp = self.client.post(reverse('logs_mycroft_action'),
                                    {'target': target, 'action': action})
            self.assertEqual(resp.status_code, 400)

    @patch('ai_lab_chatbot.mycroft.health.control',
           return_value='Started the ollama container. Ollama is answering.')
    def test_action_runs_and_reports(self, control, _):
        self.client.force_login(self.staff)
        resp = self.client.post(reverse('logs_mycroft_action'),
                                {'target': 'container', 'action': 'start'}, follow=True)
        control.assert_called_once_with('container', 'start')
        self.assertRedirects(resp, reverse('logs_mycroft'))
        self.assertContains(resp, 'Ollama is answering.')

    @patch('ai_lab_chatbot.mycroft.health.control',
           side_effect=health.ControlError('Docker refused: nvml error'))
    def test_action_failure_reported(self, control, _):
        self.client.force_login(self.staff)
        resp = self.client.post(reverse('logs_mycroft_action'),
                                {'target': 'container', 'action': 'start'}, follow=True)
        self.assertContains(resp, "start it. Docker refused: nvml error")
        self.assertContains(resp, 'alert-danger')
