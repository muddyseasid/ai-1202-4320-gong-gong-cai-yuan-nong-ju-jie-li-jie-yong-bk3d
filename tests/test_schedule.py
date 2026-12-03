from toolturn.domain import ROUTE
from toolturn.handoff_plan.service import stored
from toolturn.http_api import dispatch
from toolturn.primitives import Problem
from tests import Workspace


def query(request, borrower, start, end, **facts):
    base = {'tool_types': ['hoe', 'rake'], 'material': 'soil', 'station': 'north', 'walk_penalty': 15}
    return {'at': 1796176800, 'request': request, 'query': '借 菜园小锄', 'limit': 6,
            'facts': base | facts | {'borrower': borrower, 'start': start, 'end': end}}


class TestSchedule(Workspace):
    def schedule(self, queries, caller=None):
        return self.desk.schedule_many({'queries': queries}, caller or self.reader)

    def install_tight_catalog(self):
        row = {'audience': ['reader', 'reviewer'],
               'body': '菜园工具短柄除草锄在北区交接，轮值员须等清土后登记下一个借用人。',
               'closes': 1796185200,
               'fields': {'capacity': 1, 'cleaning_min': 10, 'handoff': 'north', 'material': 'soil',
                          'minutes': 180, 'tool_type': 'hoe', 'waiting_since': 1796175900},
               'group': 'north', 'key': 'only-hoe', 'label': '短柄除草锄', 'market': 'garden',
               'opens': 1796173200, 'revision': 1, 'tags': ['菜园', '工具']}
        self.desk.stage({'batch': 'tight-tools', 'rows': [row]})
        return self.desk.release({'batch': 'tight-tools', 'expected': 0,
                                  'aliases': self.case['aliases'], 'at': self.at})

    def test_each_gardener_gets_one_slot_on_one_edition(self):
        self.install_catalog()
        first = query('slot-a', 'gardener-a', 1796177100, 1796178900)
        second = query('slot-b', 'gardener-b', 1796182500, 1796184300)
        planned = self.schedule([first, second])
        self.assertEqual(planned['edition'], 1)
        self.assertEqual([d['edition'] for d in planned['decisions']], [1, 1])
        for decision, borrower_start in zip(planned['decisions'], (1796177100, 1796182500), strict=True):
            self.assertEqual(decision['outcome'], 'assigned')
            assignment = decision['assignment']
            self.assertEqual(assignment['asset'], 'desk-a')
            self.assertEqual(assignment['opens'], borrower_start)
            self.assertFalse(assignment['reassigned'])
            self.assertEqual(assignment['clean_until'], assignment['returns_at'] + 720)
            self.assertEqual(decision['rows'][0]['key'], assignment['asset'])

    def test_contended_favourite_is_reassigned_and_cleaning_counts(self):
        self.install_catalog()
        window = (1796177100, 1796178900)
        batch = [query('slot-a', 'gardener-a', *window), query('slot-b', 'gardener-b', *window),
                 query('slot-c', 'gardener-c', *window)]
        planned = self.schedule(batch)
        first, second, third = planned['decisions']
        self.assertEqual(first['assignment']['asset'], 'desk-a')
        self.assertFalse(first['assignment']['reassigned'])
        # The earlier short borrow holds desk-a, so the next order moves to the rake.
        self.assertEqual(second['assignment']['asset'], 'desk-b')
        self.assertTrue(second['assignment']['reassigned'])
        self.assertEqual(second['assignment']['opens'], window[0])
        # The third order waits out the committed slot plus its cleaning handover.
        self.assertEqual(third['assignment']['asset'], 'desk-a')
        self.assertEqual(third['assignment']['opens'], window[1] + 720)
        self.assertFalse(third['assignment']['reassigned'])

    def test_short_borrow_can_waitlist_the_only_fitting_tool(self):
        self.install_tight_catalog()
        short = query('slot-short', 'gardener-a', 1796177100, 1796180700)
        long = query('slot-long', 'gardener-b', 1796177100, 1796184300)
        planned = self.schedule([short, long])
        first, second = planned['decisions']
        self.assertEqual(first['outcome'], 'assigned')
        self.assertEqual(first['assignment']['asset'], 'only-hoe')
        self.assertEqual(second['outcome'], 'waitlisted')
        self.assertIsNone(second['assignment'])
        self.assertTrue(second['displaced'])
        self.assertEqual(second['filters'], {'CLEANING_HANDOFF_OCCUPIED': 1})
        self.assertEqual(second['status'], 'insufficient_evidence')
        # Without the earlier order the long borrow would have fitted exactly.
        alone = self.schedule([{**long, 'request': 'slot-long-alone'}])
        self.assertEqual(alone['decisions'][0]['outcome'], 'assigned')

    def test_repair_block_invalidates_candidates_for_the_whole_batch(self):
        self.install_catalog()
        self.desk.update({'event': 'repair-desk-a', 'kind': 'block', 'target': 'desk-a',
                          'revision': 1, 'at': self.at + 30, 'data': {}})
        batch = [query('slot-a', 'gardener-a', 1796177100, 1796178900),
                 query('slot-b', 'gardener-b', 1796182500, 1796184300)]
        planned = self.schedule(batch)
        for decision in planned['decisions']:
            self.assertEqual(decision['outcome'], 'assigned')
            self.assertEqual(decision['assignment']['asset'], 'desk-b')
            self.assertNotIn('desk-a', {row['key'] for row in decision['rows']})

    def test_invalid_request_does_not_stop_the_batch(self):
        self.install_catalog()
        window = (1796177100, 1796178900)
        broken = query('slot-b', 'gardener-b', window[1], window[0])
        planned = self.schedule([query('slot-a', 'gardener-a', *window), broken,
                                 query('slot-c', 'gardener-c', *window)])
        first, second, third = planned['decisions']
        self.assertEqual({d['edition'] for d in planned['decisions']}, {planned['edition']})
        self.assertEqual(first['outcome'], 'assigned')
        self.assertEqual(second['outcome'], 'invalid')
        self.assertEqual(second['status'], 'invalid')
        self.assertEqual(second['error'], {'error': 'BORROWING_WINDOW_INVALID'})
        self.assertIsNone(second['assignment'])
        # The invalid order consumed no capacity: the third one is scheduled as if it were absent.
        self.assertEqual(third['outcome'], 'assigned')
        self.assertEqual(third['assignment']['asset'], 'desk-b')
        self.assertTrue(third['assignment']['reassigned'])
        owner = ':'.join((self.reader.market, self.reader.role, self.reader.name))
        with self.desk.store.transaction() as connection:
            self.assertEqual(stored(connection, owner, 'slot-b')['result']['status'], 'invalid')
        self.assertEqual(self.desk.inspect()['traffic']['recent_receipts'], 3)

    def test_existing_reservation_and_cleaning_bound_the_slot(self):
        self.install_catalog()
        for event in self.case['after']:
            self.desk.update(event)
        stay_near = query('slot-a', 'gardener-a', 1796177100, 1796178900, walk_penalty=60)
        stay_near['at'] = self.at + 90
        planned = self.schedule([stay_near])
        assignment = planned['decisions'][0]['assignment']
        self.assertEqual(assignment['asset'], 'desk-a')
        self.assertEqual(assignment['opens'], 1796178500 + 720)

    def test_replay_is_idempotent_and_conflict_stays_per_request(self):
        self.install_catalog()
        batch = [query('slot-a', 'gardener-a', 1796177100, 1796178900),
                 query('slot-b', 'gardener-b', 1796182500, 1796184300)]
        first_run = self.schedule(batch)
        self.assertEqual(self.schedule(batch), first_run)
        clashing = {**batch[0], 'query': '另一把工具'}
        planned = self.schedule([clashing, query('slot-c', 'gardener-c', 1796177100, 1796178900)])
        conflict, follower = planned['decisions']
        self.assertEqual(conflict['outcome'], 'invalid')
        self.assertEqual(conflict['error'], {'error': 'REQUEST_ID_CONFLICT', 'field': 'request'})
        self.assertEqual(follower['outcome'], 'assigned')
        owner = ':'.join((self.reader.market, self.reader.role, self.reader.name))
        with self.desk.store.transaction() as connection:
            self.assertEqual(stored(connection, owner, 'slot-a')['result']['query']['effective'],
                             first_run['decisions'][0]['query']['effective'])

    def test_malformed_entries_become_invalid_decisions(self):
        self.install_catalog()
        planned = self.schedule(['not-an-object', query('slot-ok', 'gardener-a', 1796177100, 1796178900)])
        broken, healthy = planned['decisions']
        self.assertEqual(broken['outcome'], 'invalid')
        self.assertEqual(broken['error'], {'error': 'OBJECT_REQUIRED', 'field': 'query'})
        self.assertIsNone(broken['request'])
        self.assertEqual(healthy['outcome'], 'assigned')
        with self.assertRaisesRegex(Problem, 'LIST_REQUIRED_OR_TOO_LARGE'):
            self.desk.schedule_many({'queries': 'not-a-list'}, self.reader)

    def test_http_route_and_empty_desk_waitlists(self):
        status, planned = dispatch(self.desk, 'POST', ROUTE + '/batch/schedule',
                                   {'queries': [query('slot-a', 'gardener-a', 1796177100, 1796178900)]})
        self.assertEqual(status, 200)
        self.assertEqual(planned['edition'], 0)
        self.assertEqual(planned['decisions'][0]['outcome'], 'waitlisted')
        self.assertFalse(planned['decisions'][0]['displaced'])
        self.install_catalog()
        status, planned = dispatch(self.desk, 'POST', ROUTE + '/batch/schedule',
                                   {'queries': [query('slot-b', 'gardener-b', 1796177100, 1796178900)]})
        self.assertEqual((status, planned['decisions'][0]['outcome']), (200, 'assigned'))
