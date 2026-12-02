"""B requires real success; A's assisted demonstration bypass is explicitly scoped."""
import os
import tempfile
from pathlib import Path

os.environ.update(STUDY_REQUIRE_NAME='0', STUDY_LOG_PATH=str(Path(tempfile.mkdtemp()) / 'flow.db'))
from fastapi.testclient import TestClient
import main
import learning_state
from verify_support import condition_answers, ready_for_practice

# The knowledge confirmation returns home even before grammar knowledge is read.
knowledge = TestClient(main.app)
page = knowledge.get('/a/reference')
pid = knowledge.cookies['study_participant']
assert 'ホーム画面に戻る' in page.text and '前接条件の知識学習へ' not in page.text
done = knowledge.post('/a/reference/complete', data={'_study_participant': pid}, follow_redirects=False)
assert done.headers['location'] == '/a/'
course = knowledge.get('/a/').context['course']
assert course['features_known'] and not course['grammar_known']

# B's old demonstration flags cannot unlock its meaning/context gates.
b = TestClient(main.app)
b.get('/b/')
bpid = b.cookies['study_participant']
for suffix in ('f3', 'complete'):
    assert b.get('/b/word/iraira/' + suffix, follow_redirects=False).headers['location'] == '/b/word/iraira'
assert b.post('/b/word/iraira/f3/check', data={}, follow_redirects=False).status_code == 303
wrong = b.post('/b/word/iraira/meaning/check', data={'choice': 'bikkuri'})
assert not wrong.context['feedback']['ok'] and 'もう一度選ぶ' in wrong.text
assert 'href="/b/word/iraira/f3"' not in wrong.text
assert not learning_state.read(bpid, 'control', 'iraira')['meaning_passed']
right = b.post('/b/word/iraira/meaning/check', data={'choice': 'iraira'})
assert right.context['feedback']['ok'] and 'href="/b/word/iraira/f3"' in right.text
learning_state.update(bpid, 'control', 'iraira', lambda s: s.update(demo_context_reviewed=True))
assert b.get('/b/word/iraira/complete', follow_redirects=False).headers['location'] == '/b/word/iraira/f3'
questions = main.PRACTICE['iraira']
wrong_context = {f'choice_{q["ord"]}': next(e['key'] for e in main.EXPRESSIONS if e['key'] != q['correct_key']) for q in questions}
failed = b.post('/b/word/iraira/f3/check', data=wrong_context)
assert failed.context['n_correct'] == 0
assert 'href="/b/word/iraira/complete"' not in failed.text and 'もう一度選ぶ' in failed.text
assert b.get('/b/word/iraira/complete', follow_redirects=False).status_code == 303
correct = {f'choice_{q["ord"]}': q['correct_key'] for q in questions}
passed = b.post('/b/word/iraira/f3/check', data=correct)
assert 'href="/b/word/iraira/complete"' in passed.text
assert b.get('/b/word/iraira/complete').status_code == 200
assert not learning_state.read(bpid, 'control', 'iraira')['completed_via_demo']
# Retrying with a wrong meaning cannot reuse the earlier successful context.
b.post('/b/word/iraira/meaning/check', data={'choice': 'bikkuri'})
assert b.get('/b/word/iraira/complete', follow_redirects=False).headers['location'] == '/b/word/iraira'
assert not learning_state.read(bpid, 'control', 'iraira')['context_passed']

# A's one-click helper confirms all ten prerequisites, but only for iraira.
a = ready_for_practice(TestClient(main.app))
page = a.get('/a/word/iraira/f2')
lines = {e['key']: '○' if e['key'] in main.CAT_EXPRS['emo_cont'] else '×' for e in main.EXPRESSIONS}
data = {**condition_answers(), **lines, '_study_matching_session': page.context['matching_session'],
        'demo_autofill_used': '1', 'attempt_id': 'bulk-flow'}
headers = {'Accept': 'application/json'}
endpoint = '/a/word/iraira/f2/autofill/check'
for bad in ({**data, 'condition_shiteiku_action_high': '高'}, {**data, 'surutokoroda': '○'},
            {**data, 'demo_autofill_used': '0'}):
    rejected = a.post(endpoint, data=bad, headers=headers)
    assert rejected.status_code == 422 and 'x-study-receipt' not in rejected.headers
assert not learning_state.read(a.cookies['study_participant'], 'experiment', 'iraira')['matching_condition_checks']
assert a.post('/a/word/zukizuki/f2/autofill/check', data=data, headers=headers).status_code == 404
assert a.post('/b/word/iraira/f2/autofill/check', data=data, headers=headers).status_code == 404
other = ready_for_practice(TestClient(main.app))
other.get('/a/word/iraira/f2')
assert other.post(endpoint, data=data, headers=headers).status_code == 409
fresh = a.get('/a/word/iraira/f2')
assert a.post(endpoint, data=data, headers=headers).status_code == 409
data['_study_matching_session'] = fresh.context['matching_session']
checked = a.post(endpoint, data=data, headers=headers)
assert checked.status_code == 200 and checked.json()['all_correct']
assert checked.json()['context_url'] == '/a/word/iraira/f3'
state = learning_state.read(a.cookies['study_participant'], 'experiment', 'iraira')
assert len(state['matching_condition_checks']) == 10 and state['demo_autofill_used']
assert not main.pending_matching_conditions(state, data)
receipt = main.deferred_logging.open_receipt(checked.headers['x-study-receipt'], a.cookies['study_participant'], 'experiment')
assert receipt['detail']['demo_autofill_used'] and receipt['detail']['grading_scope'] == 'demo_autofill'
assert receipt['detail']['curriculum_version'] == '2026-12-02-progression'
assert all(receipt['detail']['correct_by_condition'].values())
assert a.get(checked.json()['context_url']).status_code == 200
assert a.post('/a/api/events', json={'participant_id': a.cookies['study_participant'], 'events': [],
                                   'receipts': [checked.headers['x-study-receipt']]}).status_code == 200
attempts = main.research.report(a.cookies['study_participant'])['attempts']
assert len(attempts) == 1 and 'demo_autofill' in attempts[0]['details']
print('OK: knowledge returns home; B requires meaning and context success; A one-click helper is scoped, current-session checked, and marked as assisted')
