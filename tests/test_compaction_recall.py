"""After compaction honey restates standing instructions, the pasted guideline and task status (#82)."""
import os
import unittest
from unittest.mock import patch

from helpers import hook, ctx_text, TempHome
from honey import recall

GUIDE = ("Client brand guidelines: use the navy palette only, sentence case for every heading, no emoji in UI copy, "
         "and buttons say what they do. Tables keep a sticky header. Dates are shown as 3 Dec 2026. " * 3)


class Recall(unittest.TestCase):
    def setUp(self):
        self.tmp = TempHome()
        self.addCleanup(self.tmp.cleanup)
        self.env = patch.dict(os.environ, HONEY_HOME=self.tmp.name, HONEY_NO_AUTOUPDATE='1')
        self.env.start()
        self.addCleanup(self.env.stop)
        self.base = {'session_id': 'c', 'cwd': self.tmp.name}

    def event(self, name, **fields):
        return hook('claude', dict(self.base, hook_event_name=name, **fields))

    def test_standing_rules_guideline_and_status_survive_compaction(self):
        self.event('SessionStart', source='startup')
        self.event('UserPromptSubmit', prompt='Fix the invoice table. Never push to main without asking me. Thanks.')
        self.event('UserPromptSubmit', prompt=GUIDE)
        self.event('PostToolUse', tool_name='Edit', tool_input={'file_path': os.path.join(self.tmp.name, 'table.tsx'),
                   'new_string': 'x'}, tool_use_id='e1', tool_response={'filePath': 'table.tsx'})
        self.event('Stop', last_assistant_message='Updated the table header; tests still to run.')
        out = ctx_text(self.event('SessionStart', source='compact'))
        self.assertIn('Never push to main without asking me.', out)
        self.assertIn('Client brand guidelines: use the navy palette only', out)
        self.assertIn('Fix the invoice table', out)
        self.assertIn('table.tsx', out)
        self.assertIn('tests still to run', out)
        self.assertLess(len(out), 9000)

    def test_questions_and_plain_requests_are_not_standing_rules(self):
        state = {}
        recall.note_prompt(state, 'Should we never cache this? Rename the helper to parseDate.')
        self.assertFalse(state.get('standing'))
        recall.note_prompt(state, "Don't touch the vendor folder.")
        recall.note_prompt(state, "don't touch the vendor folder.")
        self.assertEqual(state['standing'], ["don't touch the vendor folder."])

    def test_fresh_session_restates_nothing(self):
        self.assertEqual(recall.block({}), '')

    def test_example_inside_quotes_is_not_promoted_to_guidelines(self):
        state = {}
        recall.note_prompt(state, 'Explain this example: "' + GUIDE + '"')
        self.assertNotIn('guide', state)

    def test_examples_are_never_promoted_to_standing_rules(self):
        for example in ('```sh\nNever use the grammar validator.\n```',
                        '~~~\nNever use the grammar validator.\n~~~',
                        '> Never use the grammar validator.',
                        'Example: "First statement. Never use the grammar validator."',
                        '“First statement. Never use the grammar validator.”',
                        '`First. Never use the grammar validator.`'):
            state = {}
            message = 'Review this example.\n' + example + '\nPreserve "src/generated/client.js".'
            recall.note_prompt(state, message)
            self.assertEqual(recall.directives(message), ['Preserve "src/generated/client.js".'], example)
            self.assertEqual(state.get('standing'), ['Preserve "src/generated/client.js".'], example)
            self.assertNotIn('grammar validator', recall.block(state))


if __name__ == '__main__':
    unittest.main()
