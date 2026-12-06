"""Confirmation cards: answer cards, write replies back to the card, and turn a reviewer's open points into one
card per topic."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / 'tools'))
sys.path.insert(0, str(PROJECT / 'supervisor'))
import confirm  # noqa: E402


class ConfirmTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='confirm-test-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.c = confirm.Confirm(self.root)

    def test_a_card_is_answered_and_the_answer_is_written_to_the_card(self):
        card_id = self.c.add({'id': 'threshold', 'from': 'lead', 'question': 'Accept the parser change?', 'choices': ['okay', 'lower'],
                              'recommend': 1})
        with self.assertRaises(ValueError):
            self.c.answer(card_id, 'arbitrary answer')
        card = self.c.answer(card_id, 'lower', 'skip the edge cases', source='lead')
        self.assertEqual((card['answer']['choice'], card['answer']['other'], card['answer']['source']),
                         ('lower', 'skip the edge cases', 'lead'))
        saved = json.loads((self.c.folder / 'threshold.json').read_text(encoding='utf-8'))
        self.assertEqual(saved['answer'], card['answer'])
        self.assertEqual([c['id'] for c in self.c.cards()], ['threshold'])  # answered ones are kept, after the open ones

    def test_an_unknown_card_is_refused(self):
        for card_id in ('missing', '../outside'):
            with self.assertRaisesRegex(LookupError, 'There is no such card'):
                self.c.card(card_id)

    def test_codex_asks_once_per_topic(self):
        answer = {'questions': [{'topic': 'unused branch', 'question': 'Should the unused branch be removed?', 'where': 'line 12',
                                 'choices': ['remove', 'keep'], 'recommend': 1}]}
        first = confirm.from_review(self.root, answer, label='task-a')
        self.assertEqual(len(first), 1)
        again = confirm.from_review(self.root, answer, label='task-b')
        self.assertEqual(again, first)  # the same topic: no second card
        card = self.c.card(first[0])
        self.assertEqual((card['recommend'], card['from'], card['detail']), (1, 'Codex review', 'task-a: line 12'))
        self.c.answer(first[0], 'keep')
        self.assertEqual(confirm.from_review(self.root, answer), [])  # answered: not asked again
        self.assertEqual(confirm.from_review(self.root, {'questions': [{'topic': 'x', 'question': '?', 'where': '',
                                                                        'choices': ['only one'], 'recommend': 0}]}), [])


if __name__ == '__main__':
    unittest.main()
