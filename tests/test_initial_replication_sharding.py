import time
from types import SimpleNamespace

from mysql_ch_replicator.db_replicator_initial import DbReplicatorInitial, split_int_range
from mysql_ch_replicator.mysql_api import MySQLApi, build_pagination_condition


def test_build_pagination_condition_single_key():
    assert build_pagination_condition(['`id`'], ['10']) == '`id` > 10'


def test_build_pagination_condition_composite_key_matches_row_comparison():
    condition = build_pagination_condition(
        ['`id`', '`bus_time`'],
        ['10', "'2026-01-01 00:00:00'"],
    )
    assert condition == "(`id` > 10 OR (`id` = 10 AND `bus_time` > '2026-01-01 00:00:00'))"


def test_split_int_range_covers_every_value_once():
    ranges = split_int_range(1, 1000, 4)
    assert ranges == [(1, 251), (251, 501), (501, 751), (751, None)]

    covered = []
    for start, end in ranges:
        if end is None:
            covered.extend(range(start, 1001))
        else:
            covered.extend(range(start, end))
    assert covered == list(range(1, 1001))


def test_split_int_range_handles_small_span_and_single_value():
    ranges = split_int_range(5, 5, 4)
    assert ranges == [(5, 6), (6, 7), (7, 8), (8, None)]


class FakeCursor:
    def __init__(self):
        self.queries = []
        self.description = [('id',), ('bus_time',)]

    def execute(self, query):
        self.queries.append(query)

    def fetchall(self):
        return []


def make_mysql_api():
    api = object.__new__(MySQLApi)
    api.db = None
    api.last_connect_time = time.time()
    api.mysql_timezone = 'UTC'
    api.cursor = FakeCursor()
    return api


def test_get_records_uses_sargable_keyset_and_range_conditions():
    api = make_mysql_api()
    api.get_records(
        table_name='t',
        order_by=['id', 'bus_time'],
        limit=100,
        start_value=['100', "'2026-01-01 00:00:00'"],
        worker_id=1,
        total_workers=4,
        range_start=10,
        range_end=20,
    )
    query = api.cursor.queries[0]
    assert "(`id` > 100 OR (`id` = 100 AND `bus_time` > '2026-01-01 00:00:00'))" in query
    assert '`id` >= 10' in query
    assert '`id` < 20' in query
    assert 'CRC32' not in query
    assert '(`id`,`bus_time`) >' not in query


def test_get_records_falls_back_to_hash_sharding_without_range():
    api = make_mysql_api()
    api.get_records(
        table_name='t',
        order_by=['id'],
        limit=100,
        start_value=['100'],
        worker_id=1,
        total_workers=4,
    )
    query = api.cursor.queries[0]
    assert 'CRC32' in query
    assert '% 4 = 1' in query
    assert '`id` > 100' in query


def make_replicator_for_ranges(min_max, total_workers=4, saved_ranges=None):
    state = SimpleNamespace(
        tables_structure={'t': (None, SimpleNamespace(primary_keys=['id']))},
        initial_replication_ranges=saved_ranges if saved_ranges is not None else {},
        save_count=0,
    )

    def save():
        state.save_count += 1

    state.save = save
    replicator = SimpleNamespace(
        config=SimpleNamespace(initial_replication_threads=total_workers),
        state=state,
        mysql_api=SimpleNamespace(get_column_min_max=lambda table, column: min_max),
    )
    return replicator


def test_get_worker_table_ranges_persists_and_reuses_ranges():
    replicator = make_replicator_for_ranges((1, 1000))
    initial = DbReplicatorInitial(replicator)

    ranges = initial.get_worker_table_ranges('t')
    assert ranges == [(1, 251), (251, 501), (501, 751), (751, None)]
    assert replicator.state.initial_replication_ranges['t']['total_workers'] == 4

    # Simulate a parent restart: persisted ranges are reused even if data changed.
    replicator.mysql_api.get_column_min_max = lambda table, column: (1, 5000)
    assert initial.get_worker_table_ranges('t') == ranges


def test_get_worker_table_ranges_falls_back_for_non_integer_key():
    replicator = make_replicator_for_ranges(('a', 'z'))
    initial = DbReplicatorInitial(replicator)

    assert initial.get_worker_table_ranges('t') is None
    assert 't' not in replicator.state.initial_replication_ranges
