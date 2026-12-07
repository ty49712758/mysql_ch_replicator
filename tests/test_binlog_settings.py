import json
import logging
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from pymysql.err import OperationalError

from mysql_ch_replicator import binlog_replicator as binlog_replicator_module
from mysql_ch_replicator.binlog_replicator import BinlogReplicator
from mysql_ch_replicator.config import BinlogReplicatorSettings, Settings
from mysql_ch_replicator.pymysqlreplication.binlogstream import ReportSlave


def test_connection_tuning_defaults_to_unset():
    """Without configuration the pymysql defaults are kept."""
    settings = BinlogReplicatorSettings()

    assert settings.connect_timeout is None
    assert settings.heartbeat is None


@pytest.mark.parametrize('field,value', [
    ('connect_timeout', 0),
    ('connect_timeout', -1),
    ('connect_timeout', '30'),
    ('heartbeat', 0),
    ('heartbeat', -1),
    ('heartbeat', '30'),
])
def test_invalid_values_are_rejected(field, value):
    settings = BinlogReplicatorSettings(**{field: value})

    with pytest.raises(ValueError):
        settings.validate()


@pytest.mark.parametrize('field,value', [
    ('connect_timeout', 30),
    ('heartbeat', 15),
])
def test_valid_values_pass_validation(field, value):
    settings = BinlogReplicatorSettings(**{field: value})

    settings.validate()

    assert getattr(settings, field) == value


def write_config(tmp_path, binlog_replicator):
    config = tmp_path / 'config.yaml'
    lines = [
        'mysql:',
        "  host: 'localhost'",
        'clickhouse:',
        "  host: 'localhost'",
        "databases: 'test'",
        'binlog_replicator:',
        f"  data_dir: '{tmp_path / 'binlog'}'",
    ]
    lines += [f'  {key}: {value}' for key, value in binlog_replicator.items()]
    config.write_text('\n'.join(lines) + '\n')
    return str(config)


def test_values_are_read_from_the_config_file(tmp_path):
    settings = Settings()
    settings.load(write_config(tmp_path, {'connect_timeout': 30, 'heartbeat': 20}))

    assert settings.binlog_replicator.connect_timeout == 30
    assert settings.binlog_replicator.heartbeat == 20


def make_replicator(tmp_path, **binlog_replicator):
    settings = Settings()
    settings.load(write_config(tmp_path, binlog_replicator))
    settings.binlog_replicator.validate()
    return BinlogReplicator(settings)


def connection_settings_of(replicator):
    # Name-mangled attribute of BinLogStreamReader; there is no accessor.
    return replicator.stream._BinLogStreamReader__connection_settings


def test_unset_values_do_not_touch_the_stream(tmp_path):
    replicator = make_replicator(tmp_path)

    assert 'connect_timeout' not in connection_settings_of(replicator)
    assert replicator.stream.slave_heartbeat is None


def test_configured_values_are_forwarded_to_the_stream(tmp_path):
    replicator = make_replicator(tmp_path, connect_timeout=30, heartbeat=20)

    assert connection_settings_of(replicator)['connect_timeout'] == 30
    assert replicator.stream.slave_heartbeat == 20


def test_password_is_not_written_to_the_log(tmp_path, caplog):
    """BinLogStreamReader logs its parameters on startup - never the password."""
    settings = Settings()
    settings.load(write_config(tmp_path, {}))
    settings.binlog_replicator.validate()
    settings.mysql.password = 'sup3r-s3cret'

    with caplog.at_level('INFO'):
        BinlogReplicator(settings)

    assert 'sup3r-s3cret' not in caplog.text
    # the parameters are still logged, with the secret masked out
    assert "'passwd': '***'" in caplog.text


def test_report_slave_repr_hides_the_password():
    slave = ReportSlave(('host', 'user', 's3cret', 3306))

    assert 's3cret' not in repr(slave)


def test_update_state_does_not_wipe_saved_position_with_none(tmp_path):
    """A None transaction (idle, caught-up stream) must not overwrite a saved position."""
    replicator = make_replicator(tmp_path)
    transaction = ('mysql-bin.002290', 479449447)
    replicator.state.last_seen_transaction = transaction
    replicator.state.prev_last_seen_transaction = transaction

    replicator.update_state_if_required(None, force=True)

    assert replicator.state.last_seen_transaction == transaction
    assert replicator.state.prev_last_seen_transaction == transaction


def test_save_update_interval_is_short_enough_for_fetch_lag(tmp_path):
    """The fetch lag reads state.json, so the position must be persisted promptly."""
    assert BinlogReplicator.SAVE_UPDATE_INTERVAL <= 1


def test_latest_received_position_is_persisted_within_the_interval(tmp_path):
    replicator = make_replicator(tmp_path)
    replicator.state.save = Mock()
    now = time.time()

    replicator.last_state_update = now
    replicator.update_state_if_required(('mysql-bin.000010', 100))
    replicator.state.save.assert_not_called()

    replicator.last_state_update = now - BinlogReplicator.SAVE_UPDATE_INTERVAL
    replicator.update_state_if_required(('mysql-bin.000010', 200))
    replicator.state.save.assert_called_once_with()
    assert replicator.state.last_seen_transaction == ('mysql-bin.000010', 200)


POSITION_OVERFLOW_MESSAGE = 'Client requested master to start replication from position > file size'
OLD_TRANSACTION = ('mysql-bin.002342', 551616958)
NEW_TRANSACTION = ('mysql-bin.002343', 4)


def use_recovery_stream(replicator, transaction=OLD_TRANSACTION):
    stream = MagicMock()
    stream.log_file, stream.log_pos = transaction
    replicator.stream = stream
    replicator.state.last_seen_transaction = transaction
    replicator.state.prev_last_seen_transaction = transaction
    return stream


def mock_binlog_files(monkeypatch, files):
    mysql_api = Mock()
    mysql_api.get_binlog_files_with_sizes.return_value = files
    mysql_api_class = Mock(return_value=mysql_api)
    monkeypatch.setattr(binlog_replicator_module, 'MySQLApi', mysql_api_class)
    return mysql_api, mysql_api_class


def test_position_overflow_skips_to_next_binlog_without_restoring_old_position(
    tmp_path, monkeypatch, caplog,
):
    replicator = make_replicator(tmp_path)
    old_stream = use_recovery_stream(replicator)
    old_stream.__iter__.side_effect = OperationalError(1236, POSITION_OVERFLOW_MESSAGE)
    mysql_api, _ = mock_binlog_files(monkeypatch, [
        ('mysql-bin.002342', 551592542),
        ('mysql-bin.002343', 1073746343),
    ])

    killer = SimpleNamespace(kill_now=False)
    monkeypatch.setattr(binlog_replicator_module, 'GracefulKiller', Mock(return_value=killer))
    new_stream = MagicMock()

    def finish_run():
        killer.kill_now = True
        return iter([])

    new_stream.__iter__.side_effect = finish_run
    create_stream = Mock(return_value=new_stream)
    monkeypatch.setattr(replicator, '_create_stream', create_stream)

    with caplog.at_level(logging.CRITICAL):
        replicator.run()

    old_stream.close.assert_called_once_with()
    mysql_api.close.assert_called_once_with()
    create_stream.assert_called_once_with(*NEW_TRANSACTION)
    assert replicator.stream is new_stream
    assert replicator.state.last_seen_transaction == NEW_TRANSACTION
    assert replicator.state.prev_last_seen_transaction == NEW_TRANSACTION
    saved_state = json.loads((tmp_path / 'binlog' / 'state.json').read_text())
    assert saved_state['last_seen_transaction'] == list(NEW_TRANSACTION)
    assert saved_state['prev_last_seen_transaction'] == list(NEW_TRANSACTION)
    assert 'mysql-bin.002342:551616958 exceeds file size 551592542' in caplog.text
    assert 'resuming from mysql-bin.002343:4' in caplog.text


@pytest.mark.parametrize('error', [
    OperationalError(2006, 'MySQL server has gone away'),
    OperationalError(1236, 'Could not find first log file name in binary log index file'),
])
def test_other_operational_errors_do_not_skip_binlog(tmp_path, monkeypatch, error):
    replicator = make_replicator(tmp_path)
    old_stream = use_recovery_stream(replicator)
    _, mysql_api_class = mock_binlog_files(monkeypatch, [])
    create_stream = Mock()
    monkeypatch.setattr(replicator, '_create_stream', create_stream)

    assert replicator._try_skip_to_next_binlog(error) is None

    mysql_api_class.assert_not_called()
    old_stream.close.assert_not_called()
    create_stream.assert_not_called()
    assert replicator.stream is old_stream
    assert replicator.state.last_seen_transaction == OLD_TRANSACTION
    assert replicator.state.prev_last_seen_transaction == OLD_TRANSACTION


@pytest.mark.parametrize('files', [
    [],
    [('mysql-bin.002342', 551616958), ('mysql-bin.002343', 1073746343)],
    [('mysql-bin.002342', 551592542)],
])
def test_invalid_binlog_file_boundaries_do_not_skip(tmp_path, monkeypatch, files):
    replicator = make_replicator(tmp_path)
    old_stream = use_recovery_stream(replicator)
    mysql_api, _ = mock_binlog_files(monkeypatch, files)
    create_stream = Mock()
    monkeypatch.setattr(replicator, '_create_stream', create_stream)

    error = OperationalError(1236, POSITION_OVERFLOW_MESSAGE)
    assert replicator._try_skip_to_next_binlog(error) is None

    mysql_api.close.assert_called_once_with()
    old_stream.close.assert_not_called()
    create_stream.assert_not_called()
    assert replicator.stream is old_stream
    assert replicator.state.last_seen_transaction == OLD_TRANSACTION
    assert replicator.state.prev_last_seen_transaction == OLD_TRANSACTION


def test_non_numeric_binlog_suffix_does_not_skip(tmp_path, monkeypatch):
    replicator = make_replicator(tmp_path)
    transaction = ('mysql-bin.current', 10)
    old_stream = use_recovery_stream(replicator, transaction)
    _, mysql_api_class = mock_binlog_files(monkeypatch, [])
    create_stream = Mock()
    monkeypatch.setattr(replicator, '_create_stream', create_stream)

    error = OperationalError(1236, POSITION_OVERFLOW_MESSAGE)
    assert replicator._try_skip_to_next_binlog(error) is None

    mysql_api_class.assert_not_called()
    old_stream.close.assert_not_called()
    create_stream.assert_not_called()
    assert replicator.state.last_seen_transaction == transaction
    assert replicator.state.prev_last_seen_transaction == transaction


def test_binlog_file_query_failure_does_not_skip(tmp_path, monkeypatch):
    replicator = make_replicator(tmp_path)
    old_stream = use_recovery_stream(replicator)
    mysql_api, _ = mock_binlog_files(monkeypatch, [])
    mysql_api.get_binlog_files_with_sizes.side_effect = RuntimeError('query failed')
    create_stream = Mock()
    monkeypatch.setattr(replicator, '_create_stream', create_stream)

    error = OperationalError(1236, POSITION_OVERFLOW_MESSAGE)
    assert replicator._try_skip_to_next_binlog(error) is None

    mysql_api.close.assert_called_once_with()
    old_stream.close.assert_not_called()
    create_stream.assert_not_called()
    assert replicator.state.last_seen_transaction == OLD_TRANSACTION
    assert replicator.state.prev_last_seen_transaction == OLD_TRANSACTION


def test_state_save_failure_does_not_replace_stream(tmp_path, monkeypatch):
    replicator = make_replicator(tmp_path)
    old_stream = use_recovery_stream(replicator)
    mock_binlog_files(monkeypatch, [
        ('mysql-bin.002342', 551592542),
        ('mysql-bin.002343', 1073746343),
    ])
    create_stream = Mock()
    monkeypatch.setattr(replicator, '_create_stream', create_stream)
    monkeypatch.setattr(replicator.state, 'save', Mock(side_effect=OSError('disk full')))

    error = OperationalError(1236, POSITION_OVERFLOW_MESSAGE)
    with pytest.raises(OSError, match='disk full'):
        replicator._try_skip_to_next_binlog(error)

    old_stream.close.assert_not_called()
    create_stream.assert_not_called()
    assert replicator.stream is old_stream
