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
        --upload-file) cp "$2" email; exit 0 ;;
    esac
    shift
done
case "$1" in
    */responses) cp "$data" request; cp response "$out"; echo 200 ;;
    */comments) cp "$data" comment; echo '{}' > "$out" ;;
    *) echo '[]' > "$out" ;;
esac
""")
        curl.chmod(0o700)

    def git(self, *args):
        """Run Git inside the temporary repository."""
        subprocess.run(['git', *args], cwd=self.work, env=self.env, check=True)

    def review(self, severity=None, *, failed_summary=None):
        """Run the reviewer with an existing bug and an optional regression."""
        findings = [] if not severity else [dict(
            severity=severity, file='records.cgi', line=24,
            message='New regression', suggestion='Restore the check')]
        review = dict(status='fail' if severity == 'fatal' else 'pass',
                      summary='Updated splitting', reviewed=[], passed_checks=[],
                      findings=findings, unrelated_findings=[NOTE])
        (self.work / 'response').write_text(json.dumps({'output_text': json.dumps(review)}))
        env = self.env.copy()
        if failed_summary:
            env['GITHUB_STEP_SUMMARY'] = str(failed_summary)
        result = subprocess.run(['bash', str(SCRIPT)], cwd=self.work, env=env,
                                text=True, capture_output=True, timeout=30)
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
        self.assertFalse((self.work / 'comment').exists())
        self.assertFalse((self.work / 'email').exists())
        request = json.loads((self.work / 'request').read_text())
        self.assertIn('unrelated_findings', request['text']['format']['schema']['required'])
        self.assertIn('my $spf =', request['input'][1]['content'][0]['text'])

    def test_summary_failure(self):
        """Keep notes and the review verdict when opening or writing the summary fails."""
        self.review('fatal', failed_summary=self.work / 'missing' / 'summary')
        if sys.platform == 'linux' and Path('/dev/full').is_char_device():
            self.review(failed_summary='/dev/full')

    def test_mixed_findings(self):
        """Only the new regression should trigger annotations, comments and email."""
        for severity, annotation in [('attention', 'warning'), ('fatal', 'error')]:
            with self.subTest(severity=severity):
                (self.work / 'summary').write_text('Existing summary\n')
                output = self.review(severity)
                self.assertIn(f'::{annotation} file=records.cgi,line=24::New regression', output)
                self.assertTrue((self.work / 'summary').read_text().startswith('Existing summary'))
                comment = json.loads((self.work / 'comment').read_text())
                self.assertEqual(comment['position'], 12)  # Ten context lines, deletion, addition.
                self.assertIn(f'[{severity}]', comment['body'])
                self.assertNotIn('oversized manual split', comment['body'])
                email = (self.work / 'email').read_text()
                self.assertIn('New regression', email)
                self.assertNotIn('oversized manual split', email)


if __name__ == '__main__':
    unittest.main()
