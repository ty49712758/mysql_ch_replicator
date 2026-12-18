import pytest

from mysql_ch_replicator.clickhouse_api import ClickhouseApi, ClickhouseSettings, default_clause
from mysql_ch_replicator.converter import MysqlToClickhouseConverter, parse_mysql_default
from mysql_ch_replicator.table_structure import TableField, TableStructure


# --- literal default extraction -------------------------------------------------


@pytest.mark.parametrize('parameters,ch_type,expected', [
    ("DEFAULT 5", "Int32", "5"),
    ("DEFAULT -1", "Int32", "-1"),
    ("DEFAULT 5.5", "Float64", "5.5"),
    ("DEFAULT 0.5", "Decimal(10, 2)", "0.5"),
    ("DEFAULT '0'", "Int32", "0"),
    ("DEFAULT '0.5'", "Decimal(10, 2)", "0.5"),
    ("DEFAULT '0'", "Nullable(Int32)", "0"),
    ("DEFAULT 'abc'", "String", "'abc'"),
    ("DEFAULT ''", "String", "''"),
    ("DEFAULT 'it''s'", "String", "'it\\'s'"),
    ("DEFAULT 'x'", "Enum8('x'=1, 'y'=2)", "'x'"),
    ("DEFAULT 'Active'", "Enum8('active'=1, 'inactive'=2)", "'active'"),
])
def test_supported_literal_defaults(parameters, ch_type, expected):
    assert parse_mysql_default(parameters, ch_type) == expected


@pytest.mark.parametrize('parameters,ch_type,expected', [
    ("DEFAULT CURRENT_TIMESTAMP", "DateTime", "now()"),
    ("DEFAULT CURRENT_TIMESTAMP", "DateTime64", "now64(3)"),
    ("DEFAULT CURRENT_TIMESTAMP", "DateTime64(3)", "now64(3)"),
    ("DEFAULT CURRENT_TIMESTAMP", "Nullable(DateTime64)", "now64(3)"),
    ("DEFAULT CURRENT_TIMESTAMP(3)", "DateTime64", "now64(3)"),
    ("DEFAULT CURRENT_TIMESTAMP(6)", "DateTime64(6)", "now64(6)"),
    ("DEFAULT CURRENT_TIMESTAMP(3)", "Nullable(DateTime64)", "now64(3)"),
    ("DEFAULT CURRENT_TIMESTAMP(3)", "DateTime", "now()"),
    ("DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP", "DateTime64", "now64(3)"),
    ("DEFAULT CURRENT_TIMESTAMP(3) ON UPDATE CURRENT_TIMESTAMP(3)", "DateTime64", "now64(3)"),
])
def test_current_timestamp_defaults(parameters, ch_type, expected):
    assert parse_mysql_default(parameters, ch_type) == expected


@pytest.mark.parametrize('parameters,ch_type', [
    ("DEFAULT 1.5", "Int32"),
    ("DEFAULT '1.5'", "Int32"),
    ("DEFAULT NOW()", "DateTime"),
    ("DEFAULT CURRENT_DATE", "Date"),
    ("DEFAULT NULL", "Nullable(String)"),
    ("DEFAULT b'0'", "String"),
    ("DEFAULT _utf8mb4'abc'", "String"),
    ("NOT NULL", "Int32"),
    ("", "String"),
])
def test_unsupported_defaults_are_ignored(parameters, ch_type):
    assert parse_mysql_default(parameters, ch_type) == ''


def test_default_clause_rendering():
    assert default_clause('') == ''
    assert default_clause('5') == ' DEFAULT 5'


# --- CREATE TABLE ---------------------------------------------------------------


def make_converter():
    converter = MysqlToClickhouseConverter()
    return converter


def make_api():
    api = object.__new__(ClickhouseApi)
    api.database = 'db'
    api.clickhouse_settings = ClickhouseSettings()
    api.captured = []
    api.execute_command = api.captured.append
    return api


def test_create_table_carries_literal_defaults():
    converter = make_converter()
    mysql_structure = TableStructure(table_name='t')
    mysql_structure.fields = [
        TableField(name='id', field_type='bigint', parameters='NOT NULL'),
        TableField(name='age', field_type='int', parameters="NOT NULL DEFAULT 18"),
        TableField(name='name', field_type='varchar(20)', parameters="NOT NULL DEFAULT 'nobody'"),
        TableField(name='ts', field_type='timestamp', parameters="DEFAULT CURRENT_TIMESTAMP"),
    ]
    mysql_structure.primary_keys = ['id']
    mysql_structure.preprocess()

    ch_structure = converter.convert_table_structure(mysql_structure)

    api = make_api()
    api.create_table(ch_structure)

    ddl = api.captured[0]
    assert '`age` Int32 DEFAULT 18' in ddl
    assert "`name` String DEFAULT 'nobody'" in ddl
    assert '`ts` Nullable(DateTime64) DEFAULT now64(3)' in ddl


# --- ALTER TABLE ----------------------------------------------------------------


class FakeConfig:
    types_mapping = {}
    mysql_timezone = 'UTC'

    def is_database_matches(self, name):
        return True

    def is_table_matches(self, name):
        return True


class FakeClickhouseApi:
    def __init__(self):
        self.queries = []

    def get_on_cluster_clause(self):
        return ''

    def execute_command(self, query):
        self.queries.append(query)

    def execute_ddl_command(self, query, tolerated_errors=None):
        self.queries.append(query)


class FakeState:
    def __init__(self, structures):
        self.tables_structure = structures

    def save(self):
        pass


class FakeAlterDbReplicator:
    def __init__(self, mysql_structure, ch_structure):
        self.database = 'db'
        self.target_database = 'db'
        self.config = FakeConfig()
        self.state = FakeState({'t': (mysql_structure, ch_structure)})
        self.clickhouse_api = FakeClickhouseApi()

    def get_target_table_name(self, name):
        return name


def build_structure(fields):
    structure = TableStructure(table_name='t')
    # tuples are (name, type) / (name, type, parameters) / (name, type, parameters, default)
    structure.fields = [
        TableField(
            name=f[0],
            field_type=f[1],
            parameters=f[2] if len(f) > 2 else '',
            default=f[3] if len(f) > 3 else '',
        )
        for f in fields
    ]
    structure.primary_keys = ['id']
    structure.preprocess()
    return structure


BASE_MYSQL = [('id', 'bigint', '')]
BASE_CH = [('id', 'Int64', '')]


def run_alter(statement, mysql_fields=BASE_MYSQL, ch_fields=BASE_CH):
    mysql_structure = build_structure(mysql_fields)
    ch_structure = build_structure(ch_fields)
    replicator = FakeAlterDbReplicator(mysql_structure, ch_structure)
    MysqlToClickhouseConverter(replicator).convert_alter_query(statement, 'db')
    return replicator, ch_structure


def test_alter_user_statement_is_ignored():
    replicator, ch_structure = run_alter(
        "ALTER USER 'root'@'%' IDENTIFIED WITH 'mysql_native_password' AS '*hash'",
    )

    assert replicator.clickhouse_api.queries == []
    assert ch_structure.get_field('id').field_type == 'Int64'


def test_alter_add_column_carries_literal_default():
    replicator, ch_structure = run_alter(
        "ALTER TABLE `t` ADD COLUMN `country` varchar(25) DEFAULT '' NOT NULL",
    )

    assert replicator.clickhouse_api.queries == [
        "ALTER TABLE `db`.`t`  ADD COLUMN IF NOT EXISTS `country` String DEFAULT '' AFTER id",
    ]
    assert ch_structure.get_field('country').default == "''"


def test_alter_add_column_carries_current_timestamp_default():
    replicator, ch_structure = run_alter(
        "ALTER TABLE `t` ADD COLUMN `ts` timestamp DEFAULT CURRENT_TIMESTAMP",
    )

    assert replicator.clickhouse_api.queries == [
        "ALTER TABLE `db`.`t`  ADD COLUMN IF NOT EXISTS `ts` Nullable(DateTime64) DEFAULT now64(3) AFTER id",
    ]
    assert ch_structure.get_field('ts').default == 'now64(3)'


def test_alter_add_column_carries_current_timestamp_precision():
    replicator, ch_structure = run_alter(
        "ALTER TABLE `t` ADD COLUMN `ts` timestamp(3) DEFAULT CURRENT_TIMESTAMP(3)",
    )

    assert replicator.clickhouse_api.queries == [
        "ALTER TABLE `db`.`t`  ADD COLUMN IF NOT EXISTS `ts` Nullable(DateTime64(3)) DEFAULT now64(3) AFTER id",
    ]
    assert ch_structure.get_field('ts').default == 'now64(3)'


def test_alter_modify_column_carries_literal_default():
    replicator, ch_structure = run_alter(
        "ALTER TABLE `t` MODIFY COLUMN `id` bigint NOT NULL DEFAULT 9",
    )

    assert replicator.clickhouse_api.queries == [
        "ALTER TABLE `db`.`t`  MODIFY COLUMN `id` Int64 DEFAULT 9 COMMENT ''",
    ]
    assert ch_structure.get_field('id').default == '9'


def test_alter_modify_column_carries_current_timestamp_default():
    replicator, ch_structure = run_alter(
        "ALTER TABLE `t` MODIFY COLUMN `ts` timestamp(3) DEFAULT CURRENT_TIMESTAMP(3)",
        mysql_fields=[('id', 'bigint', ''), ('ts', 'timestamp(3)', '')],
        ch_fields=[('id', 'Int64', ''), ('ts', 'Nullable(DateTime64(3))', '')],
    )

    assert replicator.clickhouse_api.queries == [
        "ALTER TABLE `db`.`t`  MODIFY COLUMN `ts` Nullable(DateTime64(3)) DEFAULT now64(3) COMMENT ''",
    ]
    assert ch_structure.get_field('ts').default == 'now64(3)'


def test_alter_change_column_carries_literal_default():
    replicator, ch_structure = run_alter(
        "ALTER TABLE `t` CHANGE COLUMN `id` `id` bigint NOT NULL DEFAULT 7",
    )

    assert replicator.clickhouse_api.queries == [
        "ALTER TABLE `db`.`t`  MODIFY COLUMN id Int64 DEFAULT 7 COMMENT ''",
    ]
    assert ch_structure.get_field('id').default == '7'


# --- ALTER COLUMN SET/DROP DEFAULT ------------------------------------------------


def test_alter_column_set_default_literal():
    replicator, ch_structure = run_alter(
        "ALTER TABLE `t` ALTER COLUMN `age` SET DEFAULT 99",
        mysql_fields=[('id', 'bigint', ''), ('age', 'int(11)', 'DEFAULT NULL')],
        ch_fields=[('id', 'Int64', ''), ('age', 'Nullable(Int32)', '')],
    )

    assert replicator.clickhouse_api.queries == [
        "ALTER TABLE `db`.`t`  MODIFY COLUMN `age` Nullable(Int32) DEFAULT 99 COMMENT ''",
    ]
    assert ch_structure.get_field('age').default == '99'
    mysql_structure, _ = replicator.state.tables_structure['t']
    assert mysql_structure.get_field('age').parameters == 'DEFAULT 99'


def test_alter_column_set_default_lowercase_without_column_keyword():
    # DataGrip sends exactly this form (the case that was silently skipped)
    replicator, ch_structure = run_alter(
        'alter table `t` alter age set default 9',
        mysql_fields=[('id', 'bigint', ''), ('age', 'int(11)', 'DEFAULT NULL')],
        ch_fields=[('id', 'Int64', ''), ('age', 'Nullable(Int32)', '')],
    )

    assert replicator.clickhouse_api.queries == [
        "ALTER TABLE `db`.`t`  MODIFY COLUMN `age` Nullable(Int32) DEFAULT 9 COMMENT ''",
    ]
    assert ch_structure.get_field('age').default == '9'


def test_alter_column_set_default_string_keeps_not_null():
    replicator, ch_structure = run_alter(
        "ALTER TABLE `t` ALTER COLUMN `name` SET DEFAULT 'abc'",
        mysql_fields=[('id', 'bigint', ''), ('name', 'varchar(20)', "NOT NULL DEFAULT 'old'")],
        ch_fields=[('id', 'Int64', ''), ('name', 'String', '', "'old'")],
    )

    assert replicator.clickhouse_api.queries == [
        "ALTER TABLE `db`.`t`  MODIFY COLUMN `name` String DEFAULT 'abc' COMMENT ''",
    ]
    assert ch_structure.get_field('name').default == "'abc'"
    mysql_structure, _ = replicator.state.tables_structure['t']
    assert mysql_structure.get_field('name').parameters == "NOT NULL DEFAULT 'abc'"


def test_alter_column_set_default_current_timestamp():
    replicator, ch_structure = run_alter(
        "ALTER TABLE `t` ALTER COLUMN `ts` SET DEFAULT CURRENT_TIMESTAMP",
        mysql_fields=[('id', 'bigint', ''), ('ts', 'datetime', '')],
        ch_fields=[('id', 'Int64', ''), ('ts', 'Nullable(DateTime64)', '')],
    )

    assert replicator.clickhouse_api.queries == [
        "ALTER TABLE `db`.`t`  MODIFY COLUMN `ts` Nullable(DateTime64) DEFAULT now64(3) COMMENT ''",
    ]
    assert ch_structure.get_field('ts').default == 'now64(3)'


def test_alter_column_set_default_null_resets_to_implicit():
    replicator, ch_structure = run_alter(
        "ALTER TABLE `t` ALTER COLUMN `age` SET DEFAULT NULL",
        mysql_fields=[('id', 'bigint', ''), ('age', 'int(11)', "DEFAULT '99'")],
        ch_fields=[('id', 'Int64', ''), ('age', 'Nullable(Int32)', '', '99')],
    )

    # ClickHouse keeps the old default when MODIFY omits the DEFAULT clause,
    # so the reset has to be stated explicitly with REMOVE DEFAULT
    assert replicator.clickhouse_api.queries == [
        "ALTER TABLE `db`.`t`  MODIFY COLUMN `age` REMOVE DEFAULT",
    ]
    assert ch_structure.get_field('age').default == ''
    mysql_structure, _ = replicator.state.tables_structure['t']
    assert mysql_structure.get_field('age').parameters == 'DEFAULT NULL'


def test_alter_column_drop_default():
    replicator, ch_structure = run_alter(
        "ALTER TABLE `t` ALTER COLUMN `age` DROP DEFAULT",
        mysql_fields=[('id', 'bigint', ''), ('age', 'int(11)', "DEFAULT '99'")],
        ch_fields=[('id', 'Int64', ''), ('age', 'Nullable(Int32)', '', '99')],
    )

    assert replicator.clickhouse_api.queries == [
        "ALTER TABLE `db`.`t`  MODIFY COLUMN `age` REMOVE DEFAULT",
    ]
    assert ch_structure.get_field('age').default == ''
    mysql_structure, _ = replicator.state.tables_structure['t']
    assert mysql_structure.get_field('age').parameters == ''


def test_alter_column_drop_default_always_states_removal():
    # ClickHouse keeps the old default when MODIFY omits the DEFAULT clause,
    # so the removal is stated even when nothing is tracked in the state;
    # this also self-heals a stale tracked default. ClickHouse errors when
    # there is nothing to remove (tolerated as already-applied on replay).
    replicator, ch_structure = run_alter(
        "ALTER TABLE `t` ALTER COLUMN `age` DROP DEFAULT",
        mysql_fields=[('id', 'bigint', ''), ('age', 'int(11)', 'DEFAULT NULL')],
        ch_fields=[('id', 'Int64', ''), ('age', 'Nullable(Int32)', '')],
    )

    assert replicator.clickhouse_api.queries == [
        "ALTER TABLE `db`.`t`  MODIFY COLUMN `age` REMOVE DEFAULT",
    ]
    assert ch_structure.get_field('age').default == ''


def test_alter_modify_column_without_default_clears_tracked_default():
    replicator, ch_structure = run_alter(
        "ALTER TABLE `t` MODIFY COLUMN `id` bigint NOT NULL COMMENT 'x'",
        mysql_fields=[('id', 'bigint', 'NOT NULL')],
        ch_fields=[('id', 'Int64', '', '9')],
    )

    assert replicator.clickhouse_api.queries == [
        "ALTER TABLE `db`.`t`  MODIFY COLUMN `id` REMOVE DEFAULT",
        "ALTER TABLE `db`.`t`  MODIFY COLUMN `id` Int64 COMMENT 'x'",
    ]
    assert ch_structure.get_field('id').default == ''


def test_alter_modify_column_without_default_and_without_tracked_default():
    replicator, ch_structure = run_alter(
        "ALTER TABLE `t` MODIFY COLUMN `id` bigint NOT NULL COMMENT 'x'",
        mysql_fields=[('id', 'bigint', 'NOT NULL')],
        ch_fields=[('id', 'Int64', '')],
    )

    assert replicator.clickhouse_api.queries == [
        "ALTER TABLE `db`.`t`  MODIFY COLUMN `id` Int64 COMMENT 'x'",
    ]
    assert ch_structure.get_field('id').default == ''


def test_alter_modify_column_to_not_null_adds_backfill_default():
    replicator, ch_structure = run_alter(
        "ALTER TABLE `t` MODIFY COLUMN `cnt` int NOT NULL",
        mysql_fields=[('id', 'bigint', ''), ('cnt', 'int', 'NOT NULL')],
        ch_fields=[('id', 'Int64', ''), ('cnt', 'Nullable(Int32)', '')],
    )

    # converting Nullable -> non-Nullable: the mutation backfills the old
    # NULLs, which requires an explicit default
    assert replicator.clickhouse_api.queries == [
        "ALTER TABLE `db`.`t`  MODIFY COLUMN `cnt` Int32 DEFAULT 0 COMMENT ''",
    ]
    assert ch_structure.get_field('cnt').default == ''


def test_alter_change_column_without_default_clears_tracked_default():
    replicator, ch_structure = run_alter(
        "ALTER TABLE `t` CHANGE COLUMN `id` `id` bigint NOT NULL COMMENT 'x'",
        mysql_fields=[('id', 'bigint', 'NOT NULL')],
        ch_fields=[('id', 'Int64', '', '9')],
    )

    assert replicator.clickhouse_api.queries == [
        "ALTER TABLE `db`.`t`  MODIFY COLUMN id REMOVE DEFAULT",
        "ALTER TABLE `db`.`t`  MODIFY COLUMN id Int64 COMMENT 'x'",
    ]
    assert ch_structure.get_field('id').default == ''


def test_alter_column_set_unsupported_expression_is_skipped_with_warning(caplog):
    import logging

    with caplog.at_level(logging.WARNING, logger='mysql_ch_replicator.converter'):
        replicator, ch_structure = run_alter(
            "ALTER TABLE `t` ALTER COLUMN `age` SET DEFAULT NOW()",
            mysql_fields=[('id', 'bigint', ''), ('age', 'int(11)', 'DEFAULT NULL')],
            ch_fields=[('id', 'Int64', ''), ('age', 'Nullable(Int32)', '')],
        )

    # no DDL issued, nothing silently rewritten: the previous default stays
    assert replicator.clickhouse_api.queries == []
    assert ch_structure.get_field('age').default == ''
    assert 'cannot mirror MySQL default "NOW()"' in caplog.text


def test_alter_column_index_visibility_still_ignored():
    replicator, _ = run_alter("ALTER TABLE `t` ALTER INDEX `idx_id` VISIBLE")

    assert replicator.clickhouse_api.queries == []


def test_alter_column_mixed_set_and_drop_default():
    replicator, ch_structure = run_alter(
        "ALTER TABLE `t` ALTER COLUMN `a` SET DEFAULT 1, ALTER COLUMN `b` DROP DEFAULT",
        mysql_fields=[
            ('id', 'bigint', ''),
            ('a', 'int(11)', 'DEFAULT NULL'),
            ('b', 'int(11)', "DEFAULT 'x'"),
        ],
        ch_fields=[
            ('id', 'Int64', ''),
            ('a', 'Nullable(Int32)', ''),
            ('b', 'Nullable(Int32)', '', "'x'"),
        ],
    )

    assert replicator.clickhouse_api.queries == [
        "ALTER TABLE `db`.`t`  MODIFY COLUMN `a` Nullable(Int32) DEFAULT 1 COMMENT ''",
        "ALTER TABLE `db`.`t`  MODIFY COLUMN `b` REMOVE DEFAULT",
    ]
    assert ch_structure.get_field('a').default == '1'
    assert ch_structure.get_field('b').default == ''
    mysql_structure, _ = replicator.state.tables_structure['t']
    assert mysql_structure.get_field('a').parameters == 'DEFAULT 1'
    assert mysql_structure.get_field('b').parameters == ''