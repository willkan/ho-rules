"""Agy adapter regression tests: no provider calls or real-session mutations."""
import json
import pathlib
import tempfile
import unittest
from unittest.mock import patch

import sources
from analyze import norm, user_text


class AgySourceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.source = sources.AgySource()
        self.source.root = pathlib.Path(self.tmp.name)
        self.sid = 'example-session'
        self.logs = self.source._logs(self.sid)
        self.logs.mkdir(parents=True)
        self.history = [dict(conversationId=self.sid, workspace='/work/demo',
                             timestamp=1789820000000, display='hello')]
        self.write_history()

    def write_history(self):
        self.write(self.source.root / 'history.jsonl', self.history)

    @staticmethod
    def write(path, rows):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(''.join(json.dumps(r) + '\n' for r in rows))

    @staticmethod
    def row(idx, kind, text, source='MODEL'):
        return dict(step_index=idx, type=kind, source=source,
                    created_at=f'2026-09-19T14:00:{idx:02}Z', content=text)

    def meta(self):
        return self.source.list_sessions()[0]

    def test_index_never_reads_details_or_invents_metrics(self):
        self.write(self.logs / 'transcript_full.jsonl', [self.row(0, 'USER_INPUT', 'hello')])
        with patch.object(self.source, '_jsonl', wraps=self.source._jsonl) as read:
            meta = self.meta()
            self.assertEqual([call.args[0].name for call in read.call_args_list], ['history.jsonl'])
        for field in ('user_message_count', 'assistant_message_count', 'duration_minutes',
                      'start_time_ms', 'user_interruptions', 'model', 'reasoning_effort', 'tool_counts'):
            self.assertIsNone(meta[field], field)
        self.assertEqual(self.source.list_sessions(project='other'), [])
        self.assertEqual(self.source.list_sessions(since_ms=1789820000001), [])

    def test_full_precedence_role_boundaries_and_quotes(self):
        quote = '请只比较同一个环境里的数据' + '长' * 2200
        rows = [self.row(0, 'USER_INPUT', '<USER_REQUEST>' + quote + '</USER_REQUEST><ADDITIONAL_METADATA>PRIVATE META</ADDITIONAL_METADATA>', 'USER_EXPLICIT'),
                self.row(1, 'GENERIC', 'SECRET TOOL OUTPUT'),
                self.row(2, 'SYSTEM_MESSAGE', 'SUBAGENT TEXT', 'SYSTEM'),
                self.row(3, 'PLANNER_RESPONSE', '有独立证据才可以这么判断'),
                self.row(4, 'CHECKPOINT', 'OLD QUOTES', 'SYSTEM'),
                self.row(5, 'ERROR_MESSAGE', 'The stream was interrupted.', 'SYSTEM')]
        rows[3]['thinking'] = 'PRIVATE THINKING'
        rows[3]['tool_calls'] = [{'name': 'run_command', 'args': {'key': 'PRIVATE ARG'}}]
        self.write(self.logs / 'transcript_full.jsonl', rows)
        self.write(self.logs / 'transcript.jsonl', [self.row(9, 'PLANNER_RESPONSE', 'DUPLICATE EXPORT')])
        md = self.source.distill(self.meta())
        self.assertIn(norm(quote), user_text(md))
        self.assertNotIn(norm('有独立证据才可以这么判断'), user_text(md))
        for text in ('PRIVATE META', 'SECRET TOOL OUTPUT', 'SUBAGENT TEXT', 'OLD QUOTES',
                     'PRIVATE THINKING', 'PRIVATE ARG', 'DUPLICATE EXPORT', '<<中断>>'):
            self.assertNotIn(text, md)
        self.assertIn("'run_command': 1", md)

    def test_chunk_fallback_dedup_and_partial_line(self):
        row = self.row(0, 'USER_INPUT', 'single message', 'USER_EXPLICIT')
        self.write(self.logs / 'chunks/transcript/00000000.jsonl', [row])
        path = self.logs / 'chunks/transcript/00000001.jsonl'
        self.write(path, [row, self.row(1, 'PLANNER_RESPONSE', 'answer')])
        with path.open('a') as f:
            f.write('{unfinished')
        md = self.source.distill(self.meta())
        self.assertEqual(md.count('single message'), 1)
        self.assertIn('answer', md)

    def test_btw_preserved_ui_commands_excluded(self):
        self.history.extend([dict(self.history[0], display='/btw 具体依据是什么'),
                             dict(self.history[0], display='/usage')])
        self.write_history()
        self.write(self.logs / 'transcript.jsonl', [self.row(0, 'USER_INPUT', 'main question', 'USER_EXPLICIT')])
        md = self.source.distill(self.meta())
        self.assertIn(norm('/btw 具体依据是什么'), user_text(md))
        self.assertNotIn('/usage', md)
        self.assertIn('用户消息 2', md)

    def test_missing_transcript_not_fabricated(self):
        self.assertIsNone(self.meta()['detail_path'])
        with self.assertRaises(ValueError):
            self.source.distill(self.meta())

    def test_unknown_duration_is_not_zero_or_programmatic(self):
        meta = self.meta()
        profile = sources.profile([meta] * 5)
        self.assertIsNone(profile["median_duration_min"])
        self.assertEqual(profile["verdict"], "unknown")

    def test_no_history_session_is_discoverable(self):
        (self.source.root / 'history.jsonl').unlink()
        self.write(self.logs / 'transcript.jsonl', [self.row(0, 'USER_INPUT', 'hello', 'USER_EXPLICIT')])
        self.assertTrue(self.source.available())
        self.assertEqual(self.meta()['session_id'], self.sid)
        self.assertIn('hello', self.source.distill(self.meta()))


if __name__ == '__main__':
    unittest.main()
