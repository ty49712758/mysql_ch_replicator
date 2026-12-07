import json
from types import SimpleNamespace
from unittest.mock import Mock

from mysql_ch_replicator.runner import Runner


def make_runner(tmp_path, last_seen_transaction=None):
    runner = Runner.__new__(Runner)
    runner.config = SimpleNamespace(
        binlog_replicator=SimpleNamespace(data_dir=str(tmp_path)),
    )
    if last_seen_transaction is not None:
        state = {
            'last_seen_transaction': list(last_seen_transaction),
            'prev_last_seen_transaction': list(last_seen_transaction),
            'pid': 1,
        }
        (tmp_path / 'state.json').write_text(json.dumps(state))
    return runner


def mysql_info(master, files_sizes):
    return {
        'master': master,
        'files_sizes': files_sizes,
        'latest_file': master[0] if master else None,
    }


def test_lag_is_gap_between_local_fetch_position_and_mysql_master(tmp_path):
    runner = make_runner(tmp_path, last_seen_transaction=('mysql-bin.000002', 400))
    files_sizes = [
        ('mysql-bin.000001', 100),
        ('mysql-bin.000002', 1000),
        ('mysql-bin.000003', 200),
    ]

    status = runner._get_binlog_status(
        mysql_info(('mysql-bin.000003', 200), files_sizes),
        runner._get_last_seen_transaction(),
    )

    # latest offset: 100 + 1000 + 200 = 1300; local offset: 100 + 400 = 500
    assert status['lag_bytes'] == 800
    assert status['replicator_position'] == ['mysql-bin.000002', 400]


def test_lag_is_zero_when_caught_up(tmp_path):
    transaction = ('mysql-bin.000003', 200)
    runner = make_runner(tmp_path, last_seen_transaction=transaction)
    files_sizes = [('mysql-bin.000003', 1000)]

    status = runner._get_binlog_status(
        mysql_info(transaction, files_sizes), runner._get_last_seen_transaction(),
    )

    assert status['lag_bytes'] == 0


def test_lag_is_none_without_saved_state(tmp_path):
    runner = make_runner(tmp_path)
    files_sizes = [('mysql-bin.000003', 1000)]

    status = runner._get_binlog_status(
        mysql_info(('mysql-bin.000003', 200), files_sizes),
        runner._get_last_seen_transaction(),
    )

    assert status['lag_bytes'] is None


def test_lag_is_none_without_mysql_info(tmp_path):
    runner = make_runner(tmp_path, last_seen_transaction=('mysql-bin.000002', 400))

    status = runner._get_binlog_status(None, runner._get_last_seen_transaction())

    assert status['lag_bytes'] is None


def test_lag_is_none_without_master_status(tmp_path):
    runner = make_runner(tmp_path, last_seen_transaction=('mysql-bin.000002', 400))
    files_sizes = [('mysql-bin.000002', 1000)]

    status = runner._get_binlog_status(
        mysql_info(None, files_sizes), runner._get_last_seen_transaction(),
    )

    assert status['lag_bytes'] is None


def test_lag_is_none_when_local_binlog_file_was_purged(tmp_path):
    runner = make_runner(tmp_path, last_seen_transaction=('mysql-bin.000001', 400))
    files_sizes = [
        ('mysql-bin.000002', 1000),
        ('mysql-bin.000003', 200),
    ]

    status = runner._get_binlog_status(
        mysql_info(('mysql-bin.000003', 200), files_sizes),
        runner._get_last_seen_transaction(),
    )

    assert status['lag_bytes'] is None


def test_metrics_exposes_binlog_fetch_lag(tmp_path):
    runner = make_runner(tmp_path)
    runner.config.mysql = SimpleNamespace(host='mysql')
    runner.config.clickhouse = SimpleNamespace(host='clickhouse')
    runner._get_mysql_binlog_info = Mock(return_value={})
    runner._get_processes_status = Mock(return_value={
        'binlog_replicator': {'state': 'running', 'alive': True},
        'db_optimizer': {'state': 'running', 'alive': True},
        'db_replicators': {},
    })
    runner._get_databases_status = Mock(return_value={})
    runner._get_binlog_status = Mock(return_value={
        'mysql_latest': 'mysql-bin.000003',
        'replicator_position': ['mysql-bin.000002', 400],
        'lag_bytes': 800,
    })

    response = runner.metrics()
    metrics_text = response.body.decode()

    assert 'mysql_ch_replicator_binlog_lag_bytes 800.0' in metrics_text


def test_health_snapshots_local_position_before_reading_master(tmp_path):
    runner = make_runner(tmp_path, last_seen_transaction=('mysql-bin.000003', 100))
    order = []

    original_get_state = runner._get_binlog_state

    def tracked_get_state():
        order.append('state')
        return original_get_state()

    def tracked_mysql_info():
        order.append('mysql')
        return mysql_info(('mysql-bin.000003', 1000), [('mysql-bin.000003', 1000)])

    runner._get_binlog_state = tracked_get_state
    runner._get_mysql_binlog_info = tracked_mysql_info
    runner._get_processes_status = Mock(return_value={})
    runner._get_databases_status = Mock(return_value={})
    runner._get_overall_status = Mock(return_value='ok')

    response = runner.health()

    assert order == ['state', 'mysql']
    assert response['binlog']['lag_bytes'] == 900
