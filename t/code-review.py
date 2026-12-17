#!/usr/bin/env python3
"""Exercise the CI review script with a local diff and simulated API responses."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / 'build' / 'code-review.bash'
NOTE = 'records.cgi:24 - Both versions accept an oversized manual split.'


class CodeReview(unittest.TestCase):
    def setUp(self):
        """Create two commits and intercept all API calls and notifications."""
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.env = {
            'PATH': f'{self.work}:{os.environ["PATH"]}',
            'TMPDIR': str(self.work),
            'CODE_REVIEW_API_KEY': 'fixture',
            'CODE_REVIEW_GITHUB_TOKEN': 'fixture',
            'CODE_REVIEW_EMAIL': 'true',
            'CODE_REVIEW_SMTP_PASSWORD': 'fixture\nfixture\nci@example.org',
            'GITHUB_REPOSITORY': 'test/review',
            'GITHUB_STEP_SUMMARY': str(self.work / 'summary'),
            'CODE_REVIEW_MARKDOWN_FILE': str(self.work / 'report'),
        }
        self.git('init', '-q')
        prefix = 'my $spf = $type eq "SPF" ? $value : "";\n' + '# context\n' * 22
        for line in ['split_value($spf)', 'split_value($value) unless already_split($value)']:
            (self.work / 'records.cgi').write_text(prefix + line + ';\n')
            self.git('add', 'records.cgi')
            self.git('-c', 'user.name=Test', '-c', 'user.email=test@example.org',
                     'commit', '-qm', 'Update splitting')
        curl = self.work / 'curl'
        curl.write_text("""#!/bin/bash
set -eu
while [[ $# -gt 1 ]]; do
    case "$1" in
        --output) out="$2" ;;
        --data) data="${2#@}" ;;
        --upload-file) echo email >> calls; cp "$2" email; exit 0 ;;
    esac
    shift
done
case "$1" in
    */responses)
        echo review >> calls
        cp "$data" request
        if [[ -f first-response ]]; then
            mv first-response "$out"
        else
            cp response "$out"
        fi
        echo "${HTTP_CODE:-200}" ;;
    */comments)
        echo comment >> calls
        cat "$data" >> comments
        echo >> comments
        echo '{}' > "$out" ;;
    *) echo '[]' > "$out" ;;
esac
""")
        curl.chmod(0o700)

    def git(self, *args):
        """Run Git inside the temporary repository."""
        subprocess.run(['git', *args], cwd=self.work, env=self.env, check=True)

    def run_script(self, response, **settings):
        """Serve the response locally and capture the script's exit status and log."""
        (self.work / 'response').write_text(json.dumps(response))
        return subprocess.run(['bash', str(SCRIPT)], cwd=self.work,
                              env={**self.env, **settings}, text=True,
                              capture_output=True, timeout=30)

    def review(self, severity=None, *, failed_summary=None):
        """Run the reviewer with an existing bug and an optional regression."""
        findings = [] if not severity else [dict(
            severity=severity, file='records.cgi', line=24,
            message='New regression', suggestion='Restore the check')]
        review = dict(status='fail' if severity == 'fatal' else 'pass',
                      summary='Updated splitting', reviewed=[], passed_checks=[],
                      findings=findings, unrelated_findings=[NOTE])
        settings = {}
        if failed_summary:
            settings['GITHUB_STEP_SUMMARY'] = str(failed_summary)
        content = dict(type='output_text', text=json.dumps(review))
        result = self.run_script(dict(status='completed',
                                      output=[dict(type='message', content=[content])]),
                                 **settings)
        self.assertEqual(result.returncode, int(severity == 'fatal'), result.stderr + result.stdout)
        outputs = [result.stdout, (self.work / 'report').read_text()]
        if failed_summary:
            self.assertIn('Could not append unrelated findings to the job summary', result.stdout)
        else:
            outputs.append((self.work / 'summary').read_text())
        for output in outputs:
            self.assertIn('Unrelated findings', output)
            self.assertEqual(output.count('oversized manual split'), 1)
        return result.stdout

    def test_existing_bug_only(self):
        """An existing bug should appear in reports without notifying the author."""
        output = self.review()
        self.assertNotIn('::warning', output)
        self.assertFalse((self.work / 'comments').exists())
        self.assertFalse((self.work / 'email').exists())
        request = json.loads((self.work / 'request').read_text())
        self.assertEqual(request['max_output_tokens'], 32768)
        self.assertIn('unrelated_findings', request['text']['format']['schema']['required'])
        self.assertIn('my $spf =', request['input'][1]['content'][0]['text'])

    def test_incomplete_then_success(self):
        """Only the second attempt should annotate the change and notify the author."""
        partial = dict(status='incomplete', incomplete_details={'reason': 'max_output_tokens'},
                       usage=dict(input_tokens=2100, output_tokens=32768, total_tokens=34868,
                                  output_tokens_details={'reasoning_tokens': 32400}),
                       output=[dict(type='reasoning'),
                               dict(type='message', content=[dict(type='output_text',
                               text='{"findings": [{"severity": "attention", "line": 55,')])])
        (self.work / 'first-response').write_text(json.dumps(partial))
        log = self.review('attention')
        self.assertIn('API status: incomplete', log)
        self.assertIn('Incomplete reason: max_output_tokens', log)
        self.assertIn('input=2100', log)
        self.assertIn('output=32768', log)
        self.assertIn('reasoning=32400', log)
        self.assertIn('total=34868', log)
        self.assertIn('API status: completed', log)
        self.assertEqual([line for line in log.splitlines() if line.startswith('Output types:')],
                         ['Output types: reasoning, message, content:output_text',
                          'Output types: message, content:output_text'])
        self.assertNotIn('"line": 55', log)
        self.assertNotIn('::error', log)
        self.assertEqual(log.count('::warning file='), 1)
        self.assertEqual((self.work / 'calls').read_text().splitlines(),
                         ['review', 'review', 'comment', 'email'])

    def test_unexpected_output_types(self):
        """Log unfamiliar output types without printing their content."""
        part = dict(type='other_text', text='Private review text')
        result = self.run_script(dict(status='completed',
                                      output=[dict(type='message', content=[part])]))
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout.count('Output types: message, content:other_text'), 2)
        self.assertNotIn(part['text'], result.stdout)

    def test_truncated_review(self):
        """A complete finding inside a cut-off review cannot stand in for the review."""
        result = self.run_script({'status': 'completed',
                                  'output_text': '{"findings": [{"severity":"fatal"},'})
        self.assertEqual(result.returncode, 1)
        self.assertIn('::error', result.stdout)
        self.assertEqual((self.work / 'calls').read_text().splitlines(), ['review', 'review'])
        self.assertFalse((self.work / 'report').exists())

    def test_incomplete_with_valid_json(self):
        """The API completion status takes precedence over apparently valid output."""
        review = dict(status='pass', summary='Partial', reviewed=[], passed_checks=[],
                      findings=[], unrelated_findings=[NOTE])
        result = self.run_script(dict(status='incomplete', output_text=json.dumps(review),
                                      incomplete_details={'reason': 'max_output_tokens'}))
        self.assertEqual(result.returncode, 1)
        self.assertEqual((self.work / 'calls').read_text().splitlines(), ['review', 'review'])
        self.assertNotIn('Code review passed', result.stdout)
        self.assertFalse((self.work / 'summary').exists())

    def test_terminal_errors(self):
        """Refusals, filtering and HTTP errors should stop without a second request."""
        cases = [
            (200, dict(status='completed', output=[dict(content=[dict(type='refusal',
                        refusal='Declined')])]), 'Declined'),
            (200, dict(status='incomplete', incomplete_details={'reason': 'content_filter'}),
             'content_filter'),
            (200, dict(status='failed', error={'message': 'Job failed'}), 'Job failed'),
            (400, dict(error={'message': 'Invalid request'}), 'Invalid request'),
        ]
        for code, response, message in cases:
            with self.subTest(message=message):
                (self.work / 'calls').write_text('')
                result = self.run_script(response, HTTP_CODE=str(code))
                self.assertEqual(result.returncode, 1)
                self.assertIn(message, result.stdout)
                if message == 'Declined':
                    self.assertIn('Output types: content:refusal', result.stdout)
                self.assertEqual((self.work / 'calls').read_text().splitlines(), ['review'])

    def test_summary_failure(self):
        """Keep notes and the review verdict when opening or writing the summary fails."""
        self.review('fatal', failed_summary=self.work / 'missing' / 'summary')
        if sys.platform == 'linux' and Path('/dev/full').is_char_device():
            self.review(failed_summary='/dev/full')

    def test_independent_findings_on_one_line(self):
        """Report each distinct bug once, even when both point to the same line."""
        findings = [dict(severity='attention', file='records.cgi', line=24,
                         message=problem + '\n\nThe old code preserved `$value`.',
                         suggestion='Preserve `$value`.')
                    for problem in ['Spaces disappear.', 'Quotes disappear.']]
        review = dict(status='pass', summary='Updated splitting', reviewed=[], passed_checks=[],
                      findings=findings, unrelated_findings=[])
        result = self.run_script(dict(status='completed', output_text=json.dumps(review)),
                                 GITHUB_SERVER_URL='https://github.com')
        self.assertEqual(result.returncode, 0, result.stderr)
        comments = [json.loads(line) for line in (self.work / 'comments').read_text().splitlines()]
        self.assertEqual(len(comments), 2)
        self.assertEqual(result.stdout.count('::warning file=records.cgi,line=24'), 2)
        for finding in findings:
            matches = [c for c in comments if finding['message'] in c['body']]
            self.assertEqual(len(matches), 1)
            body = matches[0]['body']
            self.assertIn('`records.cgi:24`', body)
            self.assertIn('[View diff](https://github.com/test/review/compare/', body)
            self.assertIn('Commit by Test', body)
            self.assertIn('**Suggested fix**\n\nPreserve `$value`.', body)
            self.assertIn('`False positive`', body)

    def test_mixed_findings(self):
        """Only the new regression should trigger annotations, comments and email."""
        for severity, annotation, heading in [
            ('attention', 'warning', '\u26a0\ufe0e Needs attention'),
            ('fatal', 'error', '\u26d4\ufe0e Fatal issue'),
        ]:
            with self.subTest(severity=severity):
                (self.work / 'summary').write_text('Existing summary\n')
                output = self.review(severity)
                self.assertIn(f'::{annotation} file=records.cgi,line=24::New regression', output)
                self.assertTrue((self.work / 'summary').read_text().startswith('Existing summary'))
                comment = json.loads((self.work / 'comments').read_text().splitlines()[-1])
                self.assertEqual(comment['position'], 12)  # Ten context lines, deletion, addition.
                self.assertIn(f'### {heading}\n', comment['body'])
                self.assertNotIn('oversized manual split', comment['body'])
                email = (self.work / 'email').read_text()
                self.assertIn('New regression', email)
                self.assertNotIn('oversized manual split', email)


if __name__ == '__main__':
    unittest.main()
